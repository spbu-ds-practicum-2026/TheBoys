"""
End-to-End (DoD) and Chaos / Fault-Injection Tests on the Live Docker Compose Cluster.

Verifies the full running system through Nginx + PostgreSQL + App (x2) + Storage (x3) + Worker (x2):
1. Complete Definition of Done (DoD) user journey, boundary cases, and security checks (TR Scenarios 1-6).
2. Concurrent cross-node message ordering (Alice on Node A, Bob on Node B, identical seq 1..4 in clients & DB).
3. Storage node crash failover during Range streaming and automatic replica recovery by workers (TR Scenario 7).
4. Worker crash mid-transfer during replication, takeover by surviving worker with incremented fencing token,
   isolated active-lease fencing token verification, and byte-exact GET of restored replica (TR Scenario 8).

Strict environment separation:
- Automatically skips when the live Docker Compose stack is not running (safe for local unit runs & CI).
- Restores stopped containers and cleans up all temporary users/tracks/blobs in finally blocks.
"""

import asyncio
import hashlib
import inspect
import json
import os
import re
import subprocess
import time
from urllib.parse import urlparse
from uuid import UUID, uuid4

import pytest

try:
    import httpx
except ImportError:
    httpx = None

try:
    import asyncpg
except ImportError:
    asyncpg = None

try:
    import websockets
except ImportError:
    websockets = None


STORAGE_NODE_TO_SERVICE = {
    "storage-1": "storage",
    "storage-2": "storage-2",
    "storage-3": "storage-3",
}


def _get_nginx_url() -> str:
    url = os.getenv("TEST_NGINX_URL") or os.getenv("NGINX_URL")
    if not url:
        port = os.getenv("NGINX_PORT", "80")
        url = f"http://127.0.0.1:{port}"
    return url.rstrip("/")


def _get_ws_url(http_url: str) -> str:
    parsed = urlparse(http_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return f"{scheme}://{parsed.netloc}/ws"


def _get_origin(http_url: str) -> str:
    parsed = urlparse(http_url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _get_db_url() -> str | None:
    return os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")


async def _connect_pg(db_url: str):
    if asyncpg is None:
        pytest.skip("asyncpg is required for live E2E/chaos tests")
    clean_url = re.sub(r"^postgresql\+[a-zA-Z0-9_]+://", "postgresql://", db_url)
    return await asyncpg.connect(clean_url)


def _require_live_nginx() -> str:
    if httpx is None:
        pytest.skip("httpx is required for live E2E/chaos tests")
    nginx_url = _get_nginx_url()
    try:
        with httpx.Client(timeout=3.0, trust_env=False) as client:
            resp = client.get(f"{nginx_url}/nginx-health")
            if resp.status_code != 200:
                pytest.skip(f"Nginx is not healthy at {nginx_url} (HTTP {resp.status_code})")
    except Exception as exc:
        pytest.skip(f"Nginx reverse proxy is not reachable at {nginx_url}: {exc}")
    return nginx_url


def _require_docker_compose() -> None:
    try:
        res = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True, timeout=5)
        if res.returncode != 0:
            pytest.skip(f"Docker Compose CLI check failed: {res.stderr.strip()}")
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        pytest.skip(f"Docker Compose CLI not available: {exc}")


def _compose_ps_ids(service: str) -> list[str]:
    proc = subprocess.run(
        ["docker", "compose", "ps", "-q", service],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _ws_connect(ws_url: str, headers: dict[str, str]):
    """Cross-version helper for websockets.connect (extra_headers vs additional_headers)."""
    if websockets is None:
        pytest.skip("websockets package is required for live WebSocket E2E tests")
    params = inspect.signature(websockets.connect).parameters
    kwarg_name = "additional_headers" if "additional_headers" in params else "extra_headers"
    return websockets.connect(ws_url, **{kwarg_name: headers}, open_timeout=10, close_timeout=5)


async def _recv_until(ws, predicate, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Timed out waiting for expected WebSocket event")
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        data = json.loads(raw)
        if predicate(data):
            return data


async def _register_and_login_cookie(client: "httpx.AsyncClient", login: str, password: str) -> tuple[int, str]:
    reg = await client.post("/api/register", json={"login": login, "password": password})
    assert reg.status_code == 201, f"Registration failed for {login}: {reg.status_code} {reg.text}"
    user_id = reg.json()["user"]["id"]
    cookie = reg.cookies.get("session")
    assert cookie, "Registration must issue a signed session cookie"
    return user_id, cookie


# ============================================================================
# 1. End-to-End DoD User Journey, Boundary Cases & Security (TR Scenarios 1-6)
# ============================================================================

async def _wait_for_app_balance(url: str, timeout: float = 30.0):
    """Probe the shared WS/API upstream through nginx after unpause."""
    seen = set()
    try:
        async with asyncio.timeout(timeout), httpx.AsyncClient(
            base_url=url, trust_env=False, timeout=3.0
        ) as client:
            while len(seen) < 2:
                try:
                    response = await client.get("/health")
                    response.raise_for_status()
                    health = response.json()
                    if health.get("status") == "ok" and health.get("db_connected") and health.get("node_id"):
                        seen.add(health["node_id"])
                except httpx.HTTPError:
                    # During fail_timeout nginx may still have no available peer.
                    pass
                if len(seen) < 2:
                    await asyncio.sleep(0.25)
    except TimeoutError:
        pytest.fail(f"Expected two healthy app nodes via nginx within {timeout}s, saw {seen}")


@pytest.mark.asyncio
async def test_register_with_paused_app():
    url = _require_live_nginx()
    _require_docker_compose()
    apps = _compose_ps_ids("app")
    db_url = _get_db_url()
    if len(apps) < 2 or not db_url:
        pytest.skip("Requires two app containers and a test database")
    conn = await _connect_pg(db_url)
    logins = [f"reg_{uuid4().hex[:12]}" for _ in range(6)]
    password = "ChaosPass_123!"

    async def accounts():
        rows = await conn.fetch("SELECT login, id FROM users WHERE login = ANY($1::text[])", logins)
        return {row["login"]: row["id"] for row in rows}

    async def create(login):
        async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=10) as client:
            return await client.post("/api/register", json={"login": login, "password": password})

    try:
        await _wait_for_app_balance(url)
        subprocess.run(["docker", "pause", apps[0]], check=True, timeout=15)
        try:
            await asyncio.sleep(20)
            replies = await asyncio.gather(*(create(login) for login in logins))
            assert [r.status_code for r in replies] == [201] * len(logins)
            assert all(r.cookies.get("session") for r in replies)
            expected = {login: r.json()["user"]["id"] for login, r in zip(logins, replies)}
            assert await accounts() == expected
        finally:
            subprocess.run(["docker", "unpause", apps[0]], check=True, timeout=15)
            await _wait_for_app_balance(url)
        assert await accounts() == expected
        assert (await create(logins[0])).status_code == 409
    finally:
        try:
            await conn.execute("DELETE FROM users WHERE login = ANY($1::text[])", logins)
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_chaos_paused_app_ten_ws_handshakes():
    url = _require_live_nginx()
    _require_docker_compose()
    apps = _compose_ps_ids("app")
    db_url = _get_db_url()
    if len(apps) < 2 or not db_url:
        pytest.skip("Requires two app containers and a test database")
    conn = await _connect_pg(db_url)
    users = []
    try:
        async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
            for _ in range(10):
                uid, cookie = await _register_and_login_cookie(
                    client, f"ws_{uuid4().hex[:10]}", "ChaosPass_123!"
                )
                users.append((uid, cookie))
                client.cookies.clear()

        async def handshake(cookie):
            headers = {"Origin": _get_origin(url), "Cookie": f"session={cookie}"}
            async with _ws_connect(_get_ws_url(url), headers) as ws:
                pong = await ws.ping()
                await pong
                await _recv_until(ws, lambda ev: ev.get("type") == "dialog_sync")

        subprocess.run(["docker", "pause", apps[0]], check=True, timeout=15)
        try:
            await asyncio.sleep(16)
            async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                for _, cookie in users:
                    group.create_task(handshake(cookie))
        finally:
            subprocess.run(["docker", "unpause", apps[0]], check=True, timeout=15)
            await _wait_for_app_balance(url)
    finally:
        try:
            await conn.execute("DELETE FROM users WHERE id = ANY($1::int[])", [u for u, _ in users])
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_e2e_dod_full_user_journey_and_security():
    """
    Full live cluster acceptance test through Nginx covering TR DoD & Test Plan:
    - Security: /internal/* returns 403 externally; passwords stored strictly as hashes in PostgreSQL;
    - Auth & edge cases: registration, duplicate case-insensitive login (409), wrong password (401), login (200);
    - Web UI: /music and /chats pages served for authenticated sessions;
    - Catalog & audio streaming: track listing, case-insensitive search, empty search, full & Range 206 streaming;
    - Real-time chat via /ws: text message, idempotent retry (same seq), track card with server metadata,
      unread counters, read_ack, history sync, and online/offline presence transitions.
    """
    nginx_url = _require_live_nginx()
    db_url = _get_db_url()
    if not db_url:
        pytest.skip("TEST_DATABASE_URL / DATABASE_URL not set; skipping live E2E test")
    if websockets is None:
        pytest.skip("websockets is required for live E2E WebSocket test")

    conn = await _connect_pg(db_url)
    suffix = uuid4().hex[:8]
    alice_login = f"e2e_alice_{suffix}"
    bob_login = f"e2e_bob_{suffix}"
    alice_password = f"Secr3tAlice_{suffix}!"
    bob_password = f"Secr3tBob_{suffix}!"
    created_user_ids: list[int] = []

    try:
        # Verify storage cluster has at least one seeded track before running DoD flow
        seeded_tracks = await conn.fetchval("SELECT count(*) FROM tracks;")
        if seeded_tracks < 1:
            pytest.skip("No tracks seeded in PostgreSQL; run full 'docker compose up -d' first")

        ws_url = _get_ws_url(nginx_url)
        origin = _get_origin(nginx_url)

        async with (
            httpx.AsyncClient(base_url=nginx_url, timeout=10.0, trust_env=False) as alice_http,
            httpx.AsyncClient(base_url=nginx_url, timeout=10.0, trust_env=False) as bob_http,
        ):
            # 1. Security: external access to /internal/* MUST be blocked by Nginx
            ext_internal = await alice_http.post("/internal/deliver", json={"targets": [], "event": {}})
            assert ext_internal.status_code == 403, (
                f"Nginx must block external /internal/* with 403, got {ext_internal.status_code}"
            )

            # 2. Scenario 1: Registration, duplicate login (case-insensitive), wrong password, valid login
            alice_id, _ = await _register_and_login_cookie(alice_http, alice_login, alice_password)
            created_user_ids.append(alice_id)

            dup_resp = await alice_http.post(
                "/api/register",
                json={"login": alice_login.upper(), "password": "OtherPassword123!"},
            )
            assert dup_resp.status_code == 409, f"Expected 409 on duplicate login, got {dup_resp.status_code}"
            assert dup_resp.json().get("code") == "LOGIN_TAKEN"

            # Verify password is NEVER stored in plain text in PostgreSQL
            stored_hash = await conn.fetchval("SELECT password_hash FROM users WHERE id = $1;", alice_id)
            assert stored_hash, "password_hash must not be empty"
            assert alice_password not in stored_hash, "Plaintext password must never appear in password_hash"

            # Verify wrong password in a fresh guest session fails and keeps session unauthenticated
            async with httpx.AsyncClient(base_url=nginx_url, timeout=10.0, trust_env=False) as guest_http:
                wrong_pw = await guest_http.post(
                    "/api/login",
                    json={"login": alice_login, "password": "wrong-password"},
                )
                assert wrong_pw.status_code == 401, f"Expected 401 on wrong password, got {wrong_pw.status_code}"
                assert not guest_http.cookies.get("session"), "Failed login must not issue a session cookie"
                guest_check = await guest_http.get("/api/tracks")
                assert guest_check.status_code == 401, "Session must remain guest (401) after wrong password"

            good_login = await alice_http.post(
                "/api/login",
                json={"login": alice_login, "password": alice_password},
            )
            assert good_login.status_code == 200
            alice_cookie = good_login.cookies.get("session") or alice_http.cookies.get("session")
            assert alice_cookie

            bob_id, bob_cookie = await _register_and_login_cookie(bob_http, bob_login, bob_password)
            created_user_ids.append(bob_id)

            # Web UI smoke check via Nginx (including persistent player outside HTMX swap target, TR Scenario 3)
            music_page = await alice_http.get("/music", follow_redirects=False)
            assert music_page.status_code == 200
            assert 'id="player"' in music_page.text and 'id="catalog-root"' in music_page.text
            chats_fragment = await alice_http.get(
                "/chats",
                headers={"HX-Request": "true"},
                follow_redirects=False,
            )
            assert chats_fragment.status_code == 200
            assert 'id="chats-root"' in chats_fragment.text and 'id="player"' not in chats_fragment.text

            # 3. Scenario 2: Track catalog listing, case-insensitive search by title & artist, empty search result
            catalog_resp = await alice_http.get("/api/tracks")
            assert catalog_resp.status_code == 200
            tracks = catalog_resp.json()
            assert len(tracks) >= 2
            target_track = next(t for t in tracks if t["title"] == "Boysic Demo")
            track_id = target_track["id"]

            title_query = "dEmO"
            found_by_title = await alice_http.get("/api/tracks", params={"q": title_query})
            assert found_by_title.status_code == 200
            assert any(t["id"] == track_id for t in found_by_title.json())

            artist_query = "\u0441\u0415\u0432"
            found_by_artist = await alice_http.get("/api/tracks", params={"q": artist_query})
            assert found_by_artist.status_code == 200
            assert any(t["title"] == "\u041c\u0430\u044f\u043a" and t["artist"] == "\u0421\u0435\u0432\u0435\u0440" and t["id"] != track_id for t in found_by_artist.json())

            empty_resp = await alice_http.get("/api/tracks", params={"q": f"no_such_track_{suffix}"})
            assert empty_resp.status_code == 200
            assert empty_resp.json() == []

            # 4. Scenario 3: Full audio stream + Range seeking (206 Partial Content)
            full_stream = await alice_http.get(f"/api/tracks/{track_id}/stream")
            assert full_stream.status_code == 200, f"Full stream failed: {full_stream.status_code}"
            assert "audio/mpeg" in full_stream.headers.get("content-type", "")
            full_audio = full_stream.content
            assert len(full_audio) > 2000, "Streamed MP3 payload is unexpectedly small"

            range_stream = await alice_http.get(
                f"/api/tracks/{track_id}/stream",
                headers={"Range": "bytes=1000-1999"},
            )
            assert range_stream.status_code == 206, f"Expected 206 Partial Content, got {range_stream.status_code}"
            assert range_stream.content == full_audio[1000:2000], "Range bytes must match full audio slice exactly"

            # 5. Scenarios 4, 5, 6: User lookup, WS chat, idempotency, track card, unread & presence
            lookup_resp = await alice_http.get("/api/users", params={"login": bob_login})
            assert lookup_resp.status_code == 200, f"User lookup failed: {lookup_resp.text}"
            conversation_id = lookup_resp.json()["conversation"]["conversation_id"]

            alice_ws_headers = {"Origin": origin, "Cookie": f"session={alice_cookie}"}
            bob_ws_headers = {"Origin": origin, "Cookie": f"session={bob_cookie}"}

            live_app_nodes = await conn.fetchval(
                """
                SELECT count(*) FROM node_registry
                WHERE role = 'app' AND status = 'alive'
                  AND last_heartbeat >= now() - interval '30 seconds';
                """
            )

            async with _ws_connect(ws_url, alice_ws_headers) as alice_ws:
                await _recv_until(alice_ws, lambda ev: ev.get("type") == "dialog_sync")
                alice_node_id = await conn.fetchval(
                    "SELECT node_id FROM sessions WHERE user_id = $1 ORDER BY last_seen DESC LIMIT 1;",
                    alice_id,
                )

                # When >= 2 app nodes are live, land Bob on a DIFFERENT app node to exercise real
                # inter-node POST /internal/deliver across containers (TR Technical Scenario 4).
                bob_ws = None
                bob_node_id = None
                for attempt in range(12 if (live_app_nodes or 0) >= 2 else 1):
                    candidate = await _ws_connect(ws_url, bob_ws_headers)
                    await _recv_until(candidate, lambda ev: ev.get("type") == "dialog_sync")
                    bob_node_id = await conn.fetchval(
                        "SELECT node_id FROM sessions WHERE user_id = $1 ORDER BY last_seen DESC LIMIT 1;",
                        bob_id,
                    )
                    if (live_app_nodes or 0) < 2 or bob_node_id != alice_node_id or attempt == 11:
                        bob_ws = candidate
                        break
                    await candidate.close()
                    await asyncio.sleep(0.1)

                assert bob_ws is not None
                if (live_app_nodes or 0) >= 2:
                    assert bob_node_id != alice_node_id, (
                        f"Expected Bob to connect to a distinct app node for cross-node delivery "
                        f"(alice={alice_node_id}, bob={bob_node_id})"
                    )

                try:
                    # Online status while Bob is connected
                    status_online = await alice_http.get(f"/api/users/{bob_id}/status")
                    assert status_online.status_code == 200
                    assert status_online.json() == {"online": True}

                    # Text message from Alice -> Bob + idempotent retry with same client_msg_id
                    msg1_id = str(uuid4())
                    text_body = f"Привет, Боб! Проверка E2E ({suffix})"
                    await alice_ws.send(json.dumps({
                        "type": "send_message",
                        "client_msg_id": msg1_id,
                        "conversation_id": conversation_id,
                        "kind": "text",
                        "payload": {"text": text_body},
                    }))
                    ack1 = await _recv_until(
                        alice_ws,
                        lambda ev: ev.get("type") == "ack" and ev.get("client_msg_id") == msg1_id,
                    )
                    assert ack1["seq"] == 1

                    bob_msg1 = await _recv_until(
                        bob_ws,
                        lambda ev: ev.get("type") == "message"
                        and ev.get("conversation_id") == conversation_id
                        and ev.get("seq") == 1,
                    )
                    assert bob_msg1["payload"]["text"] == text_body

                    # Duplicate send with identical client_msg_id must NOT consume seq or duplicate
                    await alice_ws.send(json.dumps({
                        "type": "send_message",
                        "client_msg_id": msg1_id,
                        "conversation_id": conversation_id,
                        "kind": "text",
                        "payload": {"text": text_body},
                    }))
                    ack1_dup = await _recv_until(
                        alice_ws,
                        lambda ev: ev.get("type") == "ack" and ev.get("client_msg_id") == msg1_id,
                    )
                    assert ack1_dup["seq"] == 1, "Idempotent retry must return original seq without increment"

                    # Scenario 5: Track card message (client sends only track_id; server attaches metadata)
                    msg2_id = str(uuid4())
                    await alice_ws.send(json.dumps({
                        "type": "send_message",
                        "client_msg_id": msg2_id,
                        "conversation_id": conversation_id,
                        "kind": "track",
                        "payload": {"track_id": track_id},
                    }))
                    ack2 = await _recv_until(
                        alice_ws,
                        lambda ev: ev.get("type") == "ack" and ev.get("client_msg_id") == msg2_id,
                    )
                    assert ack2["seq"] == 2

                    bob_msg2 = await _recv_until(
                        bob_ws,
                        lambda ev: ev.get("type") == "message"
                        and ev.get("conversation_id") == conversation_id
                        and ev.get("seq") == 2,
                    )
                    assert bob_msg2["kind"] == "track"
                    assert bob_msg2["payload"]["track_id"] == track_id
                    assert bob_msg2["payload"]["title"] == target_track["title"]
                    assert bob_msg2["payload"]["artist"] == target_track["artist"]
                    assert bob_msg2["payload"]["duration_s"] == target_track["duration_s"]

                    # Bob plays the track directly from the received card
                    bob_play = await bob_http.get(
                        f"/api/tracks/{bob_msg2['payload']['track_id']}/stream",
                        headers={"Range": "bytes=0-511"},
                    )
                    assert bob_play.status_code == 206
                    assert bob_play.content == full_audio[:512]

                    # Scenario 6: Unread counter -> read_ack -> history sync
                    bob_convs = await bob_http.get("/api/conversations")
                    assert bob_convs.status_code == 200
                    bob_dialog = next(c for c in bob_convs.json() if c["conversation_id"] == conversation_id)
                    assert bob_dialog["last_seq"] == 2
                    assert bob_dialog["unread_count"] == 2

                    await bob_ws.send(json.dumps({
                        "type": "read",
                        "conversation_id": conversation_id,
                        "up_to_seq": 2,
                    }))
                    read_ack = await _recv_until(
                        bob_ws,
                        lambda ev: ev.get("type") == "read_ack" and ev.get("conversation_id") == conversation_id,
                    )
                    assert read_ack["last_read_seq"] == 2
                    assert read_ack["unread_count"] == 0

                    await bob_ws.send(json.dumps({"type": "ping"}))
                    ping_sync = await _recv_until(
                        bob_ws,
                        lambda ev: ev.get("type") == "dialog_sync",
                    )
                    synced_dialog = next(
                        d for d in ping_sync["dialogs"] if d["conversation_id"] == conversation_id
                    )
                    assert synced_dialog["last_seq"] == 2
                    assert synced_dialog["unread_count"] == 0

                    # Bob replies to Alice across app nodes (seq=3) and both verify identical history
                    msg3_id = str(uuid4())
                    reply_body = f"Да, слышно ({suffix})"
                    await bob_ws.send(json.dumps({
                        "type": "send_message",
                        "client_msg_id": msg3_id,
                        "conversation_id": conversation_id,
                        "kind": "text",
                        "payload": {"text": reply_body},
                    }))
                    ack3 = await _recv_until(
                        bob_ws,
                        lambda ev: ev.get("type") == "ack" and ev.get("client_msg_id") == msg3_id,
                    )
                    assert ack3["seq"] == 3

                    alice_msg3 = await _recv_until(
                        alice_ws,
                        lambda ev: ev.get("type") == "message"
                        and ev.get("conversation_id") == conversation_id
                        and ev.get("seq") == 3,
                    )
                    assert alice_msg3["payload"]["text"] == reply_body

                    await bob_ws.send(json.dumps({
                        "type": "sync",
                        "conversation_id": conversation_id,
                        "before_seq": 4,
                        "limit": 10,
                    }))
                    bob_history = await _recv_until(
                        bob_ws,
                        lambda ev: ev.get("type") == "history" and ev.get("conversation_id") == conversation_id,
                    )

                    await alice_ws.send(json.dumps({
                        "type": "sync",
                        "conversation_id": conversation_id,
                        "before_seq": 4,
                        "limit": 10,
                    }))
                    alice_history = await _recv_until(
                        alice_ws,
                        lambda ev: ev.get("type") == "history" and ev.get("conversation_id") == conversation_id,
                    )

                    expected_seq = [1, 2, 3]
                    assert [m["seq"] for m in bob_history["messages"]] == expected_seq
                    assert [m["seq"] for m in alice_history["messages"]] == expected_seq
                    assert [
                        (m["seq"], m["sender_id"], m["kind"], m["payload"]) for m in alice_history["messages"]
                    ] == [
                        (m["seq"], m["sender_id"], m["kind"], m["payload"]) for m in bob_history["messages"]
                    ], "Alice and Bob must observe identical conversation history"
                finally:
                    await bob_ws.close()

                # After Bob closes his tab/WS, session is removed and Alice observes offline status
                offline_confirmed = False
                for _ in range(15):
                    st = await alice_http.get(f"/api/users/{bob_id}/status")
                    if st.status_code == 200 and st.json() == {"online": False}:
                        offline_confirmed = True
                        break
                    await asyncio.sleep(0.3)
                assert offline_confirmed, "Expected Bob to become offline after closing WebSocket"
    finally:
        if created_user_ids:
            await conn.execute("DELETE FROM users WHERE id = ANY($1::int[]);", created_user_ids)
        await conn.close()


@pytest.mark.asyncio
async def test_e2e_concurrent_cross_node_message_ordering():
    """
    Live cluster verification of identical message ordering under concurrent cross-node sends:
    - Alice connects via Nginx to app node A; Bob connects to distinct app node B.
    - Both start sending concurrently: Alice sends A1 -> waits for ACK -> sends A2;
      Bob simultaneously sends B1 -> waits for ACK -> sends B2.
    - Both clients (via live WS and history sync) and PostgreSQL must observe the exact same
      4 (seq, text) pairs with seq = [1, 2, 3, 4], preserving A1 < A2 and B1 < B2 without
      fixing which sender gets seq = 1.
    """
    nginx_url = _require_live_nginx()
    db_url = _get_db_url()
    if not db_url:
        pytest.skip("TEST_DATABASE_URL / DATABASE_URL not set; skipping concurrent ordering E2E test")
    if websockets is None:
        pytest.skip("websockets is required for concurrent ordering E2E test")

    conn = await _connect_pg(db_url)
    suffix = uuid4().hex[:8]
    alice_login = f"e2e_ord_alice_{suffix}"
    bob_login = f"e2e_ord_bob_{suffix}"
    password = f"OrderPass_{suffix}!"
    created_user_ids: list[int] = []

    try:
        live_app_nodes = await conn.fetchval(
            """
            SELECT count(*) FROM node_registry
            WHERE role = 'app' AND status = 'alive'
              AND last_heartbeat >= now() - interval '30 seconds';
            """
        )
        if (live_app_nodes or 0) < 2:
            pytest.skip(f"Need at least 2 live app nodes for cross-node concurrent ordering, found {live_app_nodes}")

        ws_url = _get_ws_url(nginx_url)
        origin = _get_origin(nginx_url)

        async with (
            httpx.AsyncClient(base_url=nginx_url, timeout=10.0, trust_env=False) as alice_http,
            httpx.AsyncClient(base_url=nginx_url, timeout=10.0, trust_env=False) as bob_http,
        ):
            alice_id, alice_cookie = await _register_and_login_cookie(alice_http, alice_login, password)
            created_user_ids.append(alice_id)
            bob_id, bob_cookie = await _register_and_login_cookie(bob_http, bob_login, password)
            created_user_ids.append(bob_id)

            lookup_resp = await alice_http.get("/api/users", params={"login": bob_login})
            assert lookup_resp.status_code == 200, f"User lookup failed: {lookup_resp.text}"
            conversation_id = lookup_resp.json()["conversation"]["conversation_id"]

            alice_ws_headers = {"Origin": origin, "Cookie": f"session={alice_cookie}"}
            bob_ws_headers = {"Origin": origin, "Cookie": f"session={bob_cookie}"}

            async with _ws_connect(ws_url, alice_ws_headers) as alice_ws:
                await _recv_until(alice_ws, lambda ev: ev.get("type") == "dialog_sync")
                alice_node_id = await conn.fetchval(
                    "SELECT node_id FROM sessions WHERE user_id = $1 ORDER BY last_seen DESC LIMIT 1;",
                    alice_id,
                )

                bob_ws = None
                bob_node_id = None
                for attempt in range(16):
                    candidate = await _ws_connect(ws_url, bob_ws_headers)
                    await _recv_until(candidate, lambda ev: ev.get("type") == "dialog_sync")
                    bob_node_id = await conn.fetchval(
                        "SELECT node_id FROM sessions WHERE user_id = $1 ORDER BY last_seen DESC LIMIT 1;",
                        bob_id,
                    )
                    if bob_node_id != alice_node_id or attempt == 15:
                        bob_ws = candidate
                        break
                    await candidate.close()
                    await asyncio.sleep(0.1)

                assert bob_ws is not None
                assert bob_node_id != alice_node_id, (
                    f"Expected Alice and Bob on distinct app nodes (alice={alice_node_id}, bob={bob_node_id})"
                )

                try:
                    a1_text, a2_text = f"A1-{suffix}", f"A2-{suffix}"
                    b1_text, b2_text = f"B1-{suffix}", f"B2-{suffix}"
                    start_barrier = asyncio.Barrier(2)

                    async def run_sender(ws, texts: tuple[str, str]):
                        acks: dict[str, int] = {}
                        peer_messages: list[tuple[int, str]] = []

                        async def wait_ack(msg_id: str) -> int:
                            deadline = time.monotonic() + 10.0
                            while True:
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    raise TimeoutError(f"Timed out waiting for ACK of {msg_id}")
                                ev = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
                                if ev.get("type") == "ack" and ev.get("client_msg_id") == msg_id:
                                    return ev["seq"]
                                if ev.get("type") == "message" and ev.get("conversation_id") == conversation_id:
                                    peer_messages.append((ev["seq"], ev["payload"]["text"]))

                        await start_barrier.wait()
                        for text in texts:
                            msg_id = str(uuid4())
                            await ws.send(json.dumps({
                                "type": "send_message",
                                "client_msg_id": msg_id,
                                "conversation_id": conversation_id,
                                "kind": "text",
                                "payload": {"text": text},
                            }))
                            acks[text] = await wait_ack(msg_id)
                        return acks, peer_messages

                    (alice_acks, alice_live_peer), (bob_acks, bob_live_peer) = await asyncio.gather(
                        run_sender(alice_ws, (a1_text, a2_text)),
                        run_sender(bob_ws, (b1_text, b2_text)),
                    )

                    # Drain any remaining peer push deliveries before syncing full history
                    async def drain_peer(ws, collected: list[tuple[int, str]], expected_count: int):
                        deadline = time.monotonic() + 10.0
                        while len(collected) < expected_count:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            ev = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
                            if ev.get("type") == "message" and ev.get("conversation_id") == conversation_id:
                                collected.append((ev["seq"], ev["payload"]["text"]))

                    await asyncio.gather(
                        drain_peer(alice_ws, alice_live_peer, 2),
                        drain_peer(bob_ws, bob_live_peer, 2),
                    )

                    # Request full history via sync from both clients on their respective app nodes
                    await alice_ws.send(json.dumps({
                        "type": "sync",
                        "conversation_id": conversation_id,
                        "since_seq": 0,
                        "limit": 10,
                    }))
                    alice_history = await _recv_until(
                        alice_ws,
                        lambda ev: ev.get("type") == "history" and ev.get("conversation_id") == conversation_id,
                    )

                    await bob_ws.send(json.dumps({
                        "type": "sync",
                        "conversation_id": conversation_id,
                        "since_seq": 0,
                        "limit": 10,
                    }))
                    bob_history = await _recv_until(
                        bob_ws,
                        lambda ev: ev.get("type") == "history" and ev.get("conversation_id") == conversation_id,
                    )

                    alice_pairs = [(m["seq"], m["payload"]["text"]) for m in alice_history["messages"]]
                    bob_pairs = [(m["seq"], m["payload"]["text"]) for m in bob_history["messages"]]
                    db_rows = await conn.fetch(
                        """
                        SELECT seq, payload->>'text' AS text
                        FROM messages
                        WHERE conversation_id = $1
                        ORDER BY seq ASC;
                        """,
                        conversation_id,
                    )
                    db_pairs = [(r["seq"], r["text"]) for r in db_rows]

                    assert alice_pairs == bob_pairs == db_pairs, (
                        f"Clients and DB must observe identical (seq, text) order: "
                        f"alice={alice_pairs}, bob={bob_pairs}, db={db_pairs}"
                    )
                    assert [seq for seq, _ in db_pairs] == [1, 2, 3, 4], (
                        f"Expected contiguous seq 1..4 without gaps, got {db_pairs}"
                    )
                    assert {text for _, text in db_pairs} == {a1_text, a2_text, b1_text, b2_text}

                    # Also verify live WS push + own ACK view matches DB for both clients
                    alice_live_view = sorted([(seq, txt) for txt, seq in alice_acks.items()] + alice_live_peer)
                    bob_live_view = sorted([(seq, txt) for txt, seq in bob_acks.items()] + bob_live_peer)
                    assert alice_live_view == db_pairs, f"Alice live view mismatch: {alice_live_view} != {db_pairs}"
                    assert bob_live_view == db_pairs, f"Bob live view mismatch: {bob_live_view} != {db_pairs}"

                    seq_by_text = {text: seq for seq, text in db_pairs}
                    assert seq_by_text[a1_text] < seq_by_text[a2_text], (
                        f"Expected A1 before A2, got {seq_by_text}"
                    )
                    assert seq_by_text[b1_text] < seq_by_text[b2_text], (
                        f"Expected B1 before B2, got {seq_by_text}"
                    )
                finally:
                    await bob_ws.close()
    finally:
        if created_user_ids:
            await conn.execute("DELETE FROM users WHERE id = ANY($1::int[]);", created_user_ids)
        await conn.close()


# ============================================================================
# 2. Chaos Tests: Mid-Stream Failover & Storage Node Auto-Repair (TR Sc. 3, 7)
# ============================================================================

@pytest.mark.asyncio
async def test_chaos_mid_stream_storage_failover_live():
    """
    Live chaos verification of mid-response storage failure and Range failover (docs/testplan.md ТС 3, 7):
    1. Creates a temporary 256 KiB track stored on two live storage nodes:
       - X: throttled test storage endpoint inside the cluster network (listed first in replicas so App picks X first);
       - Y: real 'storage-2' container holding the full original blob.
    2. Opens a streaming GET /api/tracks/{id}/stream through Nginx -> App -> X and receives part of
       the still-open HTTP response.
    3. Abruptly stops X WHILE the HTTP response is still open and incomplete.
    4. While X is dead, requests Range: bytes=<first_unreceived_byte>- through Nginx, confirms Y ('storage-2')
       served the 206 continuation, and verifies prefix + continuation == original MP3 byte-for-byte.
    """
    nginx_url = _require_live_nginx()
    _require_docker_compose()
    db_url = _get_db_url()
    if not db_url:
        pytest.skip("TEST_DATABASE_URL / DATABASE_URL not set; skipping mid-stream failover test")
    for svc in ("storage", "storage-2"):
        if not _compose_ps_ids(svc):
            pytest.skip(f"Compose service '{svc}' is not running; skipping mid-stream failover test")

    conn = await _connect_pg(db_url)
    suffix = uuid4().hex[:8]
    stream_track_id: UUID = uuid4()
    x_node_id = f"storage-x-{suffix}"
    y_node_id = "storage-2"
    y_service = STORAGE_NODE_TO_SERVICE[y_node_id]
    test_login = f"chaos_midstream_{suffix}"
    test_password = f"MidStream_{suffix}!"
    user_id: int | None = None
    x_proc: subprocess.Popen | None = None

    # 256 KiB non-repeating payload; X flushes 128 KiB (> Nginx proxy_buffers) then blocks mid-response
    payload_size = 262144
    first_chunk_size = 131072
    payload_bytes = b"\xff\xfb\x90\x00" + bytes((i * 29 + 11) % 256 for i in range(payload_size - 4))
    expected_sha256 = hashlib.sha256(payload_bytes).hexdigest()

    async def _read_x_signal(proc: subprocess.Popen, prefix: str, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stderr_out = proc.stderr.read() if (proc.poll() is not None and proc.stderr is not None) else ""
                raise TimeoutError(f"Timed out waiting for '{prefix}' from mid-stream X server ({stderr_out})")
            line = await asyncio.wait_for(asyncio.to_thread(proc.stdout.readline), timeout=remaining)
            if not line:
                stderr_out = proc.stderr.read() if proc.stderr is not None else ""
                raise RuntimeError(f"Mid-stream X server exited unexpectedly: {stderr_out}")
            stripped = line.strip()
            if stripped.startswith(prefix):
                return stripped

    try:
        # 1. Upload full original payload to real surviving storage node Y ('storage-2')
        upload_y_script = "\n".join([
            "import os, urllib.request",
            f"PAYLOAD = b'\\xff\\xfb\\x90\\x00' + bytes((i * 29 + 11) % 256 for i in range({payload_size - 4}))",
            f"req = urllib.request.Request('http://127.0.0.1:8000/blobs/{stream_track_id}', "
            "data=PAYLOAD, method='PUT', headers={'X-Internal-Secret': os.environ['INTERNAL_SECRET']})",
            "with urllib.request.urlopen(req, timeout=10) as resp:",
            "    assert resp.status in (201, 204), f'Unexpected upload status {resp.status}'",
        ])
        upload_proc = subprocess.run(
            ["docker", "compose", "exec", "-T", y_service, "python", "-c", upload_y_script],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert upload_proc.returncode == 0, f"Failed to upload track to {y_service}: {upload_proc.stderr}"

        # 2. Launch storage node X inside 'storage' container: flushes first 128 KiB and holds connection open
        #    until ABORT arrives on stdin, then exits immediately mid-response (os._exit(1)).
        x_server_script = "\n".join([
            "import hmac, os, sys, threading, time",
            "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer",
            f"TRACK_PATH = '/blobs/{stream_track_id}'",
            f"PAYLOAD = b'\\xff\\xfb\\x90\\x00' + bytes((i * 29 + 11) % 256 for i in range({payload_size - 4}))",
            "SECRET = os.environ.get('INTERNAL_SECRET', '')",
            "def _watch_stdin():",
            "    for line in sys.stdin:",
            "        if line.strip() in ('ABORT', 'QUIT'):",
            "            os._exit(1)",
            "    os._exit(0)",
            "threading.Thread(target=_watch_stdin, daemon=True).start()",
            "watchdog = threading.Timer(60.0, lambda: os._exit(0))",
            "watchdog.daemon = True",
            "watchdog.start()",
            "class Handler(BaseHTTPRequestHandler):",
            "    protocol_version = 'HTTP/1.1'",
            "    def log_message(self, format, *args):",
            "        pass",
            "    def do_GET(self):",
            "        provided = self.headers.get('X-Internal-Secret', '')",
            "        if not SECRET or not hmac.compare_digest(provided.encode(), SECRET.encode()):",
            "            self.send_response(403)",
            "            self.send_header('Content-Length', '0')",
            "            self.end_headers()",
            "            return",
            "        if self.path != TRACK_PATH:",
            "            self.send_response(404)",
            "            self.send_header('Content-Length', '0')",
            "            self.end_headers()",
            "            return",
            "        self.send_response(200)",
            "        self.send_header('Content-Type', 'audio/mpeg')",
            "        self.send_header('Accept-Ranges', 'bytes')",
            "        self.send_header('Content-Length', str(len(PAYLOAD)))",
            "        self.send_header('Connection', 'close')",
            "        self.end_headers()",
            "        try:",
            f"            self.wfile.write(PAYLOAD[:{first_chunk_size}])",
            "            self.wfile.flush()",
            "            print('X_PARTIAL_SENT', flush=True)",
            "            # Keep HTTP response open mid-transfer until test triggers ABORT",
            "            while True:",
            "                time.sleep(0.5)",
            "        except (BrokenPipeError, ConnectionResetError, OSError):",
            "            pass",
            "server = ThreadingHTTPServer(('0.0.0.0', 0), Handler)",
            "print(f'READY:{server.server_address[1]}', flush=True)",
            "server.serve_forever()",
        ])
        x_proc = subprocess.Popen(
            ["docker", "compose", "exec", "-T", "storage", "python", "-u", "-c", x_server_script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        ready_line = await _read_x_signal(x_proc, "READY:", timeout=15.0)
        x_port = int(ready_line.split(":", 1)[1])

        # Register X (first replica -> smaller replicas.id -> chosen first by App) and Y ('storage-2')
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO node_registry (node_id, role, endpoint_url, last_heartbeat, status)
                VALUES ($1, 'storage', $2, now() + interval '5 minutes', 'alive');
                """,
                x_node_id,
                f"http://storage:{x_port}",
            )
            await conn.execute(
                """
                INSERT INTO tracks (id, title, artist, duration_s, size_bytes)
                VALUES ($1, $2, 'MidStreamChaos', 15, $3);
                """,
                stream_track_id,
                f"MidStream Track {suffix}",
                payload_size,
            )
            await conn.execute(
                "INSERT INTO replicas (track_id, node_id, status) VALUES ($1, $2, 'active');",
                stream_track_id,
                x_node_id,
            )
            await conn.execute(
                "INSERT INTO replicas (track_id, node_id, status) VALUES ($1, $2, 'active');",
                stream_track_id,
                y_node_id,
            )

        async with httpx.AsyncClient(base_url=nginx_url, timeout=15.0, trust_env=False) as client:
            user_id, _ = await _register_and_login_cookie(client, test_login, test_password)

            # 3. Start streaming GET through Nginx -> App -> X and stop X WHILE response is still open
            received_prefix = bytearray()
            x_stopped_mid_stream = False
            stream_aborted = False

            try:
                async with client.stream("GET", f"/api/tracks/{stream_track_id}/stream") as stream_resp:
                    assert stream_resp.status_code == 200
                    assert int(stream_resp.headers.get("content-length", "0")) == payload_size

                    async for chunk in stream_resp.aiter_bytes():
                        received_prefix.extend(chunk)
                        if not x_stopped_mid_stream and len(received_prefix) >= 32768:
                            # Confirm X is actively serving this open stream, then crash X mid-response
                            await _read_x_signal(x_proc, "X_PARTIAL_SENT", timeout=10.0)
                            x_stopped_mid_stream = True
                            assert x_proc.stdin is not None
                            x_proc.stdin.write("ABORT\n")
                            x_proc.stdin.flush()
                            x_proc.stdin.close()
                            await asyncio.to_thread(x_proc.wait, 10)
            except (httpx.HTTPError, httpx.StreamError):
                stream_aborted = True

            assert x_stopped_mid_stream, "Did not receive partial chunk from open response before stopping X"
            assert x_proc.poll() is not None, "Storage node X must be stopped before requesting Range continuation"
            assert 0 < len(received_prefix) < payload_size, (
                f"Expected incomplete partial transfer after mid-stream crash of X, got {len(received_prefix)}/{payload_size}"
            )
            assert stream_aborted or len(received_prefix) < payload_size
            prefix_bytes = bytes(received_prefix)
            assert prefix_bytes == payload_bytes[:len(prefix_bytes)], "Partial prefix bytes from X mismatch original"

            # 4. While X is dead, request Range continuation starting from the exact first unreceived byte
            first_missing = len(prefix_bytes)
            range_resp = await client.get(
                f"/api/tracks/{stream_track_id}/stream",
                headers={"Range": f"bytes={first_missing}-"},
            )
            assert range_resp.status_code == 206, (
                f"Expected 206 Range failover from Y after X crashed mid-stream, got {range_resp.status_code}"
            )
            assert range_resp.headers.get("content-range") == (
                f"bytes {first_missing}-{payload_size - 1}/{payload_size}"
            )

            # Confirm the Range continuation actually came from surviving node Y ('storage-2')
            y_logs = subprocess.run(
                ["docker", "compose", "logs", "--tail=80", y_service],
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert y_logs.returncode == 0
            assert any(
                f"GET /blobs/{stream_track_id}" in line and "206" in line
                for line in y_logs.stdout.splitlines()
            ), f"Expected {y_service} logs to contain a 206 GET /blobs/{stream_track_id} line; logs:\n{y_logs.stdout[-1000:]}"

            # Confirm prefix + Y continuation matches the original MP3 byte-for-byte
            assembled = prefix_bytes + range_resp.content
            assert assembled == payload_bytes, (
                f"Reassembled mid-stream failover bytes mismatch: {len(assembled)} vs {len(payload_bytes)}"
            )
            assert hashlib.sha256(assembled).hexdigest() == expected_sha256
    finally:
        if x_proc is not None:
            try:
                if x_proc.stdin and not x_proc.stdin.closed:
                    x_proc.stdin.close()
            except Exception:
                pass
            if x_proc.poll() is None:
                x_proc.terminate()
                try:
                    x_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    x_proc.kill()
                    x_proc.wait(timeout=5)
        if user_id is not None:
            await conn.execute("DELETE FROM users WHERE id = $1;", user_id)
        await conn.execute("DELETE FROM tracks WHERE id = $1;", stream_track_id)
        await conn.execute("DELETE FROM node_registry WHERE node_id = $1;", x_node_id)
        await conn.close()
        cleanup_y = (
            "from pathlib import Path; "
            "root = Path('/data'); "
            f"(root / '{stream_track_id}').unlink(missing_ok=True); "
            f"(root / '{stream_track_id}.sha256').unlink(missing_ok=True)"
        )
        subprocess.run(
            ["docker", "compose", "exec", "-T", y_service, "python", "-c", cleanup_y],
            capture_output=True,
            text=True,
            timeout=10,
        )


@pytest.mark.asyncio
async def test_chaos_storage_node_failure_failover_and_auto_repair():
    """
    Live chaos verification of TR Technical Scenario 7:
    1. Identifies a seeded track with 2 active replicas on 2 of the 3 live storage containers.
    2. Stops one storage container holding a replica ('docker compose stop <victim>').
    3. Immediately verifies that Range audio streaming through Nginx succeeds via the surviving replica.
    4. Waits for the live repair_worker containers to detect the dead storage heartbeat (>30s),
       mark the dead node's replica as 'lost', and automatically replicate the track to the 3rd storage node.
    5. Restarts the stopped storage container in finally so the cluster returns to 3 live storage nodes.
    """
    nginx_url = _require_live_nginx()
    _require_docker_compose()
    db_url = _get_db_url()
    if not db_url:
        pytest.skip("TEST_DATABASE_URL / DATABASE_URL not set; skipping storage chaos test")

    for svc in ("storage", "storage-2", "storage-3", "worker"):
        if not _compose_ps_ids(svc):
            pytest.skip(f"Compose service '{svc}' is not running; skipping live storage chaos test")

    conn = await _connect_pg(db_url)
    suffix = uuid4().hex[:8]
    test_login = f"chaos_storage_{suffix}"
    test_password = f"ChaosPass_{suffix}!"
    user_id: int | None = None
    victim_service: str | None = None
    victim_node_id: str | None = None

    try:
        live_storage_rows = await conn.fetch(
            """
            SELECT node_id FROM node_registry
            WHERE role = 'storage' AND status = 'alive'
              AND last_heartbeat >= now() - interval '30 seconds'
            ORDER BY node_id;
            """
        )
        live_storage_ids = {r["node_id"] for r in live_storage_rows}
        if len(live_storage_ids) < 3:
            pytest.skip(f"Need 3 live storage nodes for Scenario 7 chaos test, found: {live_storage_ids}")

        track_row = await conn.fetchrow("SELECT id, title FROM tracks LIMIT 1;")
        if track_row is None:
            pytest.skip("No seeded track found in PostgreSQL")
        track_id = track_row["id"]

        rep_rows = await conn.fetch(
            """
            SELECT node_id FROM replicas
            WHERE track_id = $1 AND status = 'active'
            ORDER BY id;
            """,
            track_id,
        )
        initial_holders = [r["node_id"] for r in rep_rows if r["node_id"] in live_storage_ids]
        assert len(initial_holders) == 2, f"Expected 2 active replicas before chaos, found: {initial_holders}"

        standby_nodes = sorted(live_storage_ids - set(initial_holders))
        assert len(standby_nodes) >= 1, "Expected at least one standby storage node without a copy"
        expected_target = standby_nodes[0]

        victim_node_id = initial_holders[0]
        surviving_node_id = initial_holders[1]
        victim_service = STORAGE_NODE_TO_SERVICE.get(victim_node_id)
        if not victim_service:
            pytest.skip(f"Cannot map storage node_id '{victim_node_id}' to a docker compose service")

        async with httpx.AsyncClient(base_url=nginx_url, timeout=15.0, trust_env=False) as client:
            user_id, _ = await _register_and_login_cookie(client, test_login, test_password)

            # Capture full reference MP3 and initial prefix before fault injection
            full_resp = await client.get(f"/api/tracks/{track_id}/stream")
            assert full_resp.status_code == 200
            full_audio = full_resp.content
            assert len(full_audio) > 2000
            expected_sha256 = hashlib.sha256(full_audio).hexdigest()

            head_resp = await client.get(
                f"/api/tracks/{track_id}/stream",
                headers={"Range": "bytes=0-999"},
            )
            assert head_resp.status_code == 206
            head_bytes = head_resp.content
            assert head_bytes == full_audio[:1000]

            # A paused container accepts TCP but never returns headers.
            subprocess.run(["docker", "compose", "pause", victim_service], check=True, timeout=15)
            try:
                paused = await client.get(
                    f"/api/tracks/{track_id}/stream", headers={"Range": "bytes=0-999"}
                )
                catalog = await client.get("/api/tracks")
                assert (paused.status_code, catalog.status_code) == (206, 200)
                assert paused.content == head_bytes
            finally:
                subprocess.run(["docker", "compose", "unpause", victim_service], check=True, timeout=15)

            # Inject failure: stop one storage container holding a replica
            stop_proc = subprocess.run(
                ["docker", "compose", "stop", "-t", "2", victim_service],
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert stop_proc.returncode == 0, f"Failed to stop {victim_service}: {stop_proc.stderr}"

            # Immediate playback failover: request continuation from byte 1000 and verify byte-exact reassembly
            failover_ok = False
            last_status = None
            for _ in range(5):
                resp = await client.get(
                    f"/api/tracks/{track_id}/stream",
                    headers={"Range": "bytes=1000-"},
                )
                last_status = resp.status_code
                if resp.status_code == 206 and (head_bytes + resp.content) == full_audio:
                    failover_ok = True
                    break
                await asyncio.sleep(0.5)
            assert failover_ok, (
                f"Audio Range failover reassembly failed after stopping {victim_service} (last HTTP {last_status})"
            )

            # Wait for live workers to detect heartbeat timeout (>30s) and restore 2nd replica on standby node
            repaired = False
            deadline = time.monotonic() + 75.0
            last_snapshot = {}
            while time.monotonic() < deadline:
                replicas_now = await conn.fetch(
                    "SELECT node_id, status FROM replicas WHERE track_id = $1;",
                    track_id,
                )
                status_map = {r["node_id"]: r["status"] for r in replicas_now}
                active_set = {nid for nid, st in status_map.items() if st == "active"}
                last_snapshot = status_map
                if (
                    status_map.get(victim_node_id) == "lost"
                    and surviving_node_id in active_set
                    and expected_target in active_set
                    and len(active_set) == 2
                ):
                    repaired = True
                    break
                await asyncio.sleep(2.0)

            assert repaired, (
                f"Worker did not restore lost replica from {victim_node_id} to {expected_target} within 75s; "
                f"final replicas state: {last_snapshot}"
            )

            # Confirm a completed replication job exists for this track
            completed_jobs = await conn.fetchval(
                "SELECT count(*) FROM jobs WHERE track_id = $1 AND task_type = 'replicate' AND status = 'completed';",
                track_id,
            )
            assert completed_jobs >= 1, "Expected at least one completed 'replicate' job in PostgreSQL"

            # While victim X is STILL stopped, read full blobs directly from BOTH Y (surviving) and Z (restored)
            # via their internal HTTP API and compare both byte-for-byte against the original audio.
            surviving_service = STORAGE_NODE_TO_SERVICE.get(surviving_node_id)
            target_service = STORAGE_NODE_TO_SERVICE.get(expected_target)
            assert surviving_service and target_service, (
                f"Expected compose service mapping for Y={surviving_node_id} and Z={expected_target}"
            )
            direct_get_script = "\n".join([
                "import os, sys, urllib.request",
                f"req = urllib.request.Request('http://127.0.0.1:8000/blobs/{track_id}', "
                "headers={'X-Internal-Secret': os.environ['INTERNAL_SECRET']})",
                "with urllib.request.urlopen(req, timeout=15) as resp:",
                "    assert resp.status == 200, f'Expected HTTP 200, got {resp.status}'",
                "    sys.stdout.buffer.write(resp.read())",
            ])
            for label, svc in (("Y (surviving)", surviving_service), ("Z (restored)", target_service)):
                get_proc = subprocess.run(
                    ["docker", "compose", "exec", "-T", svc, "python", "-c", direct_get_script],
                    capture_output=True,
                    timeout=20,
                )
                assert get_proc.returncode == 0, (
                    f"Direct GET from {label} ({svc}) failed while X is stopped: "
                    f"{get_proc.stderr.decode('utf-8', 'ignore')}"
                )
                assert get_proc.stdout == full_audio, (
                    f"Direct blob from {label} ({svc}) does not match original audio byte-for-byte "
                    f"({len(get_proc.stdout)} vs {len(full_audio)} bytes)"
                )
                assert hashlib.sha256(get_proc.stdout).hexdigest() == expected_sha256

            after_repair = await client.get(f"/api/tracks/{track_id}/stream")
            assert after_repair.status_code == 200
            assert after_repair.content == full_audio
    finally:
        if victim_service:
            subprocess.run(
                ["docker", "compose", "start", victim_service],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if victim_node_id:
                restore_deadline = time.monotonic() + 30.0
                while time.monotonic() < restore_deadline:
                    alive = await conn.fetchval(
                        """
                        SELECT true FROM node_registry
                        WHERE node_id = $1 AND status = 'alive'
                          AND last_heartbeat >= now() - interval '15 seconds';
                        """,
                        victim_node_id,
                    )
                    if alive:
                        break
                    await asyncio.sleep(1.0)
        if user_id is not None:
            await conn.execute("DELETE FROM users WHERE id = $1;", user_id)
        await conn.close()


# ============================================================================
# 3. Chaos Test: Worker Crash During Lease & Fencing Token Takeover (TR Sc. 8)
# ============================================================================

@pytest.mark.asyncio
async def test_chaos_worker_failure_lease_takeover_and_fencing_live():
    """
    Live chaos verification of TR Technical Scenario 8:
    1. Enqueues a genuine 'pending' replication job for a temporary track whose single active
       replica is served by a throttled test source endpoint inside the storage network.
    2. Waits until a real repair_worker claims the job and begins streaming the file, then stops
       that exact worker container ('docker stop -t 1 <cid>') mid-transfer.
    3. Waits for the lease to expire and for the surviving worker to claim the same job with an
       incremented fencing_token and begin transferring the file.
    4. While the job is STILL active ('running') under the new owner, verifies that a PUT with the
       stale fencing_token and valid audio bytes is rejected with HTTP 409 ('Replication lease expired')
       and does NOT create the file on the target node (GET returns 404).
       (The positive PUT with the active fencing_token is verified in a separate isolated test with
       its own file and job so the target blob here can ONLY appear via surviving worker #2's write.)
    5. Releases the transfer, verifies the surviving worker completes the same job with the new
       fencing_token, and verifies a full GET of the restored replica returns the exact original bytes.
    6. Restarts the stopped worker and cleans up all temporary DB rows and blob files in finally.
    """
    _require_docker_compose()
    db_url = _get_db_url()
    if not db_url:
        pytest.skip("TEST_DATABASE_URL / DATABASE_URL not set; skipping worker chaos test")

    worker_cids = _compose_ps_ids("worker")
    if len(worker_cids) < 2:
        pytest.skip(f"Need at least 2 running 'worker' containers for Scenario 8 chaos test, found {len(worker_cids)}")
    for svc in ("storage", "storage-2", "storage-3"):
        if not _compose_ps_ids(svc):
            pytest.skip(f"Storage service '{svc}' is not running; skipping worker chaos test")

    conn = await _connect_pg(db_url)
    tmp_track_id: UUID = uuid4()
    src_node_id = f"storage-src-{tmp_track_id.hex[:8]}"
    stopped_worker_cid: str | None = None
    stopped_worker_id: str | None = None
    source_server_proc: subprocess.Popen | None = None

    # Deterministic 64 KiB non-repeating payload (large enough to trickle mid-transfer safely)
    payload_size = 65536
    payload_bytes = b"\xff\xfb\x90\x00" + bytes((i * 31 + 7) % 256 for i in range(payload_size - 4))
    expected_sha256 = hashlib.sha256(payload_bytes).hexdigest()

    async def _read_server_signal(proc: subprocess.Popen, prefix: str, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stderr_out = ""
                if proc.poll() is not None and proc.stderr is not None:
                    stderr_out = proc.stderr.read()
                raise TimeoutError(f"Timed out waiting for '{prefix}' from throttled source server ({stderr_out})")
            line = await asyncio.wait_for(asyncio.to_thread(proc.stdout.readline), timeout=remaining)
            if not line:
                stderr_out = proc.stderr.read() if proc.stderr is not None else ""
                raise RuntimeError(f"Throttled source server exited unexpectedly: {stderr_out}")
            stripped = line.strip()
            if stripped.startswith(prefix):
                return stripped

    try:
        # Resolve the real worker_id ("worker-<hostname>") for every running worker container
        worker_id_to_cid: dict[str, str] = {}
        for cid in worker_cids:
            host_proc = subprocess.run(
                ["docker", "exec", cid, "sh", "-c", "echo -n ${NODE_ID:-worker-$(hostname)}"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert host_proc.returncode == 0 and host_proc.stdout.strip(), (
                f"Failed to determine worker_id for container {cid}: {host_proc.stderr}"
            )
            worker_id_to_cid[host_proc.stdout.strip()] = cid

        # Launch a temporary throttled HTTP source inside the 'storage' container so workers stream
        # real bytes from it over theboys_net and we can observe exact transfer starts deterministically.
        source_server_script = "\n".join([
            "import hmac, os, sys, threading, time",
            "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer",
            f"TRACK_PATH = '/blobs/{tmp_track_id}'",
            f"PAYLOAD = b'\\xff\\xfb\\x90\\x00' + bytes((i * 31 + 7) % 256 for i in range({payload_size - 4}))",
            "SECRET = os.environ.get('INTERNAL_SECRET', '')",
            "lock = threading.Lock()",
            "attempts = 0",
            "release_second = threading.Event()",
            "def _watch_stdin():",
            "    for line in sys.stdin:",
            "        cmd = line.strip()",
            "        if cmd == 'RELEASE':",
            "            release_second.set()",
            "        elif cmd == 'QUIT':",
            "            break",
            "    os._exit(0)",
            "threading.Thread(target=_watch_stdin, daemon=True).start()",
            "watchdog = threading.Timer(120.0, lambda: os._exit(0))",
            "watchdog.daemon = True",
            "watchdog.start()",
            "class Handler(BaseHTTPRequestHandler):",
            "    protocol_version = 'HTTP/1.1'",
            "    def log_message(self, format, *args):",
            "        pass",
            "    def do_GET(self):",
            "        global attempts",
            "        provided = self.headers.get('X-Internal-Secret', '')",
            "        if not SECRET or not hmac.compare_digest(provided.encode(), SECRET.encode()):",
            "            self.send_response(403)",
            "            self.send_header('Content-Length', '0')",
            "            self.send_header('Connection', 'close')",
            "            self.end_headers()",
            "            return",
            "        if self.path != TRACK_PATH:",
            "            self.send_response(404)",
            "            self.send_header('Content-Length', '0')",
            "            self.send_header('Connection', 'close')",
            "            self.end_headers()",
            "            return",
            "        with lock:",
            "            attempts += 1",
            "            attempt_no = attempts",
            "        self.send_response(200)",
            "        self.send_header('Content-Type', 'audio/mpeg')",
            "        self.send_header('Content-Length', str(len(PAYLOAD)))",
            "        self.send_header('Connection', 'close')",
            "        self.end_headers()",
            "        try:",
            "            pos = 4096",
            "            self.wfile.write(PAYLOAD[:pos])",
            "            self.wfile.flush()",
            "            time.sleep(0.15)",
            "            self.wfile.write(PAYLOAD[pos:pos + 256])",
            "            self.wfile.flush()",
            "            pos += 256",
            "            print(f'TRANSFER_STARTED:{attempt_no}', flush=True)",
            "            while pos < len(PAYLOAD):",
            "                if attempt_no >= 2 and release_second.is_set():",
            "                    self.wfile.write(PAYLOAD[pos:])",
            "                    self.wfile.flush()",
            "                    break",
            "                end = min(pos + 256, len(PAYLOAD))",
            "                self.wfile.write(PAYLOAD[pos:end])",
            "                self.wfile.flush()",
            "                pos = end",
            "                time.sleep(0.25)",
            "        except (BrokenPipeError, ConnectionResetError, OSError):",
            "            pass",
            "server = ThreadingHTTPServer(('0.0.0.0', 0), Handler)",
            "print(f'READY:{server.server_address[1]}', flush=True)",
            "server.serve_forever()",
        ])

        source_server_proc = subprocess.Popen(
            ["docker", "compose", "exec", "-T", "storage", "python", "-u", "-c", source_server_script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        ready_line = await _read_server_signal(source_server_proc, "READY:", timeout=15.0)
        src_port = int(ready_line.split(":", 1)[1])

        # Atomically register the temporary source node, track, single active replica, and a PENDING job
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO node_registry (node_id, role, endpoint_url, last_heartbeat, status)
                VALUES ($1, 'storage', $2, now() + interval '5 minutes', 'alive');
                """,
                src_node_id,
                f"http://storage:{src_port}",
            )
            await conn.execute(
                """
                INSERT INTO tracks (id, title, artist, duration_s, size_bytes)
                VALUES ($1, $2, 'ChaosTest', 10, $3);
                """,
                tmp_track_id,
                f"Chaos Lease Track {tmp_track_id.hex[:6]}",
                payload_size,
            )
            await conn.execute(
                "INSERT INTO replicas (track_id, node_id, status) VALUES ($1, $2, 'active');",
                tmp_track_id,
                src_node_id,
            )
            job_id = await conn.fetchval(
                """
                INSERT INTO jobs (task_type, track_id, status)
                VALUES ('replicate', $1, 'pending')
                RETURNING id;
                """,
                tmp_track_id,
            )

        # 1. Wait until a real worker claims the pending job and starts transferring the file
        await _read_server_signal(source_server_proc, "TRANSFER_STARTED:1", timeout=25.0)

        first_row = await conn.fetchrow(
            "SELECT id, status, worker_id, fencing_token FROM jobs WHERE id = $1;",
            job_id,
        )
        assert first_row is not None and first_row["status"] == "running", (
            f"Expected job {job_id} to be running during first file transfer, got {first_row}"
        )
        first_worker_id = first_row["worker_id"]
        first_token = first_row["fencing_token"]
        assert first_worker_id in worker_id_to_cid, (
            f"Active job owner {first_worker_id} not found among running workers {list(worker_id_to_cid)}"
        )
        assert first_token >= 1, f"Expected initial fencing_token >= 1, got {first_token}"

        first_worker_cid = worker_id_to_cid[first_worker_id]
        surviving_worker_ids = set(worker_id_to_cid.keys()) - {first_worker_id}

        # Stop the exact worker currently copying the file mid-transfer
        stopped_worker_cid = first_worker_cid
        stopped_worker_id = first_worker_id
        stop_w1 = subprocess.run(
            ["docker", "stop", "-t", "1", first_worker_cid],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert stop_w1.returncode == 0, f"Failed to stop worker container {first_worker_cid}: {stop_w1.stderr}"

        # 2. Wait for lease expiry (~20s) and surviving worker takeover + start of second transfer
        await _read_server_signal(source_server_proc, "TRANSFER_STARTED:2", timeout=45.0)

        takeover_row = await conn.fetchrow(
            """
            SELECT id, status, worker_id, fencing_token, (lease_until > now()) AS lease_active
            FROM jobs
            WHERE id = $1;
            """,
            job_id,
        )
        assert takeover_row is not None and takeover_row["status"] == "running", (
            f"Expected job {job_id} to be active ('running') after takeover, got {takeover_row}"
        )
        assert takeover_row["lease_active"] is True, "Takeover job lease must currently be active"
        second_worker_id = takeover_row["worker_id"]
        second_token = takeover_row["fencing_token"]
        assert second_worker_id in surviving_worker_ids, (
            f"Expected surviving worker in {surviving_worker_ids} to own job, got {second_worker_id}"
        )
        assert second_token > first_token, (
            f"Fencing token must increment on takeover (old={first_token}, new={second_token})"
        )

        # Identify the real target storage node chosen by repair_worker for this track
        target_node_id = max(
            ("storage-1", "storage-2", "storage-3"),
            key=lambda nid: hashlib.sha256(f"{tmp_track_id}:{nid}".encode()).digest(),
        )
        target_service = STORAGE_NODE_TO_SERVICE[target_node_id]

        # 3. Stale fencing-token verification WHILE the job is still active ('running'):
        #    Send ONLY the stale-token PUT with valid audio bytes to the target storage node.
        #    It MUST be rejected with 409 ('Replication lease expired'), and GET MUST still return 404
        #    so the file on target can ONLY appear when surviving worker #2 itself writes it.
        stale_probe_script = "\n".join([
            "import os, urllib.error, urllib.request",
            f"PAYLOAD = b'\\xff\\xfb\\x90\\x00' + bytes((i * 31 + 7) % 256 for i in range({payload_size - 4}))",
            f"url = 'http://127.0.0.1:8000/blobs/{tmp_track_id}'",
            "secret = os.environ['INTERNAL_SECRET']",
            "stale_req = urllib.request.Request(url, data=PAYLOAD, method='PUT', headers={"
            "'X-Internal-Secret': secret, "
            f"'X-Replication-Job': '{job_id}', "
            f"'X-Fencing-Token': '{first_token}'"
            "})",
            "try:",
            "    urllib.request.urlopen(stale_req, timeout=5)",
            "    raise SystemExit('Expected HTTP 409 for stale fencing token, but request succeeded')",
            "except urllib.error.HTTPError as e:",
            "    body = e.read().decode('utf-8', 'ignore')",
            "    assert e.code == 409, f'Expected 409 for stale token, got {e.code}: {body}'",
            "    assert 'Replication lease expired' in body, f'Expected lease-expired 409, got: {body}'",
            "get_req = urllib.request.Request(url, headers={'X-Internal-Secret': secret})",
            "try:",
            "    urllib.request.urlopen(get_req, timeout=5)",
            "    raise SystemExit('Target blob must not exist before surviving worker writes it')",
            "except urllib.error.HTTPError as e:",
            "    assert e.code == 404, f'Expected 404 before worker write, got {e.code}'",
        ])
        fencing_proc = subprocess.run(
            ["docker", "compose", "exec", "-T", target_service, "python", "-c", stale_probe_script],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert fencing_proc.returncode == 0, (
            f"Stale fencing token check failed on {target_service}: {fencing_proc.stderr}"
        )

        # 3b. While surviving worker #2's lease is STILL active, verify the other two stale-owner refusals
        #     through the real stock repair_worker.repair code paths:
        #     - lease renewal with stale first_token fails and cancels the stale copy task;
        #     - replica registration / job completion with stale first_token fails and leaves catalog unchanged.
        from services.storage import repair_worker

        clean_dsn = re.sub(r"^postgresql\+[a-zA-Z0-9_]+://", "postgresql://", db_url)
        stale_job = {"id": job_id, "track_id": tmp_track_id, "fencing_token": first_token}
        orig_copy_track = repair_worker.copy_track

        async with asyncpg.create_pool(clean_dsn, min_size=1, max_size=2) as worker_pool:
            try:
                # Refusal #2 (stock lease-renewal loop in repair_worker.repair):
                # Block copy_track indefinitely; after 5s repair() attempts UPDATE jobs SET lease_until ...
                # with stale first_token, gets None, cancels copy_track, and returns without renewing.
                stale_copy_cancelled = False

                async def blocking_copy_track(client, track, source, target, job):
                    nonlocal stale_copy_cancelled
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        stale_copy_cancelled = True
                        raise

                repair_worker.copy_track = blocking_copy_track
                await asyncio.wait_for(repair_worker.repair(worker_pool, None, stale_job), timeout=12.0)
                assert stale_copy_cancelled is True, (
                    "Expected stock repair_worker.repair() to fail stale lease renewal and cancel copying"
                )

                # Refusal #3 (stock completion & replica-registration transaction in repair_worker.repair):
                # Let copy_track finish immediately so repair() enters its real DB completion transaction
                # with stale first_token; it must NOT complete the job or alter the replicas catalog.
                stale_reg_copy_called = False

                async def noop_copy_track(client, track, source, target, job):
                    nonlocal stale_reg_copy_called
                    stale_reg_copy_called = True

                repair_worker.copy_track = noop_copy_track
                await repair_worker.repair(worker_pool, None, stale_job)
                assert stale_reg_copy_called is True
            finally:
                repair_worker.copy_track = orig_copy_track

        # Confirm BEFORE new owner finishes that job ownership & replicas catalog are completely unchanged
        still_active_row = await conn.fetchrow(
            "SELECT status, worker_id, fencing_token FROM jobs WHERE id = $1;",
            job_id,
        )
        assert still_active_row is not None
        assert still_active_row["status"] == "running", (
            f"Stale worker must not complete job owned by {second_worker_id}, got {still_active_row}"
        )
        assert still_active_row["worker_id"] == second_worker_id
        assert still_active_row["fencing_token"] == second_token

        replicas_before_finish = {
            r["node_id"]
            for r in await conn.fetch(
                "SELECT node_id FROM replicas WHERE track_id = $1 AND status = 'active';",
                tmp_track_id,
            )
        }
        assert replicas_before_finish == {src_node_id}, (
            f"Catalog must remain unchanged ({ {src_node_id} }) before new owner completes, got {replicas_before_finish}"
        )

        # 4. Release the throttled transfer so surviving worker #2 completes the same job
        assert source_server_proc.stdin is not None
        source_server_proc.stdin.write("RELEASE\n")
        source_server_proc.stdin.flush()

        completed_row = None
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            row = await conn.fetchrow(
                "SELECT id, status, worker_id, fencing_token FROM jobs WHERE id = $1;",
                job_id,
            )
            if row and row["status"] == "completed":
                completed_row = row
                break
            await asyncio.sleep(0.5)

        assert completed_row is not None, f"Surviving worker did not complete job {job_id} within 25s"
        assert completed_row["worker_id"] == second_worker_id, (
            f"Expected job {job_id} to be completed by {second_worker_id}, got {completed_row['worker_id']}"
        )
        assert completed_row["fencing_token"] == second_token, (
            f"Expected completed fencing_token {second_token}, got {completed_row['fencing_token']}"
        )

        # Verify 2 active replicas exist (source + newly replicated target)
        active_nodes = {
            r["node_id"]
            for r in await conn.fetch(
                "SELECT node_id FROM replicas WHERE track_id = $1 AND status = 'active';",
                tmp_track_id,
            )
        }
        assert active_nodes == {src_node_id, target_node_id}, (
            f"Expected active replicas on {{{src_node_id}, {target_node_id}}}, got {active_nodes}"
        )

        # 5. Verify full GET of the newly created replica returns the exact original bytes
        verify_get_script = "\n".join([
            "import hashlib, os, urllib.request",
            f"EXPECTED = b'\\xff\\xfb\\x90\\x00' + bytes((i * 31 + 7) % 256 for i in range({payload_size - 4}))",
            f"req = urllib.request.Request('http://127.0.0.1:8000/blobs/{tmp_track_id}', "
            "headers={'X-Internal-Secret': os.environ['INTERNAL_SECRET']})",
            "with urllib.request.urlopen(req, timeout=10) as resp:",
            "    assert resp.status == 200, f'Expected HTTP 200, got {resp.status}'",
            "    data = resp.read()",
            "assert data == EXPECTED, f'GET bytes mismatch: got {len(data)} bytes vs {len(EXPECTED)}'",
            f"assert hashlib.sha256(data).hexdigest() == '{expected_sha256}', 'SHA-256 mismatch'",
        ])
        verify_get_proc = subprocess.run(
            ["docker", "compose", "exec", "-T", target_service, "python", "-c", verify_get_script],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert verify_get_proc.returncode == 0, (
            f"Full GET verification on {target_service} failed: {verify_get_proc.stderr}"
        )
    finally:
        # 1. Stop temporary throttled source server process
        if source_server_proc is not None:
            try:
                if source_server_proc.stdin:
                    source_server_proc.stdin.close()
            except Exception:
                pass
            if source_server_proc.poll() is None:
                source_server_proc.terminate()
                try:
                    source_server_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    source_server_proc.kill()
                    source_server_proc.wait(timeout=5)

        # 2. Restore stopped worker container and wait for heartbeat
        if stopped_worker_cid:
            subprocess.run(["docker", "start", stopped_worker_cid], capture_output=True, text=True, timeout=20)
            if stopped_worker_id:
                restore_deadline = time.monotonic() + 25.0
                while time.monotonic() < restore_deadline:
                    alive = await conn.fetchval(
                        """
                        SELECT true FROM node_registry
                        WHERE node_id = $1 AND status = 'alive'
                          AND last_heartbeat >= now() - interval '15 seconds';
                        """,
                        stopped_worker_id,
                    )
                    if alive:
                        break
                    await asyncio.sleep(1.0)

        # 3. Clean up temporary track (cascades to replicas & jobs), source node, and blob files
        await conn.execute("DELETE FROM tracks WHERE id = $1;", tmp_track_id)
        await conn.execute("DELETE FROM node_registry WHERE node_id = $1;", src_node_id)
        await conn.close()

        cleanup_script = (
            "from pathlib import Path; "
            f"root = Path('/data'); "
            f"(root / '{tmp_track_id}').unlink(missing_ok=True); "
            f"(root / '{tmp_track_id}.sha256').unlink(missing_ok=True)"
        )
        for svc in ("storage", "storage-2", "storage-3"):
            subprocess.run(
                ["docker", "compose", "exec", "-T", svc, "python", "-c", cleanup_script],
                capture_output=True,
                text=True,
                timeout=10,
            )


@pytest.mark.asyncio
async def test_storage_fencing_token_isolation_live():
    """
    Isolated live verification of storage fencing-token enforcement using a dedicated
    track and active replication job (separate from the worker-crash recovery test):
    - Sends two PUT requests with IDENTICAL valid audio bytes to the same storage node while
      the job is active ('running', fencing_token=2, lease_until > now()):
      1. Stale token (1) MUST be rejected with HTTP 409 ('Replication lease expired') and leave
         no file on disk (GET returns 404).
      2. Active token (2) MUST be accepted with HTTP 201 and serve exact bytes on full GET (200).
      3. Even after the file exists with identical bytes, stale token (1) is STILL rejected with
         409 ('Replication lease expired'), while active token (2) returns 204 idempotently.
    """
    _require_docker_compose()
    db_url = _get_db_url()
    if not db_url:
        pytest.skip("TEST_DATABASE_URL / DATABASE_URL not set; skipping storage fencing isolation test")
    if not _compose_ps_ids("storage"):
        pytest.skip("Storage service 'storage' is not running; skipping storage fencing isolation test")

    conn = await _connect_pg(db_url)
    probe_track_id: UUID = uuid4()
    payload_size = 8192
    payload_bytes = b"\xff\xfb\x90\x00" + bytes((i * 19 + 13) % 256 for i in range(payload_size - 4))
    expected_sha256 = hashlib.sha256(payload_bytes).hexdigest()

    try:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO tracks (id, title, artist, duration_s, size_bytes)
                VALUES ($1, $2, 'FencingTest', 10, $3);
                """,
                probe_track_id,
                f"Fencing Probe {probe_track_id.hex[:6]}",
                payload_size,
            )
            probe_job_id = await conn.fetchval(
                """
                INSERT INTO jobs (task_type, track_id, status, worker_id, fencing_token, lease_until)
                VALUES ('replicate', $1, 'running', $2, 2, now() + interval '30 seconds')
                RETURNING id;
                """,
                probe_track_id,
                f"fencing-probe-{probe_track_id.hex[:8]}",
            )

        isolation_probe_script = "\n".join([
            "import hashlib, os, urllib.error, urllib.request",
            f"PAYLOAD = b'\\xff\\xfb\\x90\\x00' + bytes((i * 19 + 13) % 256 for i in range({payload_size - 4}))",
            f"url = 'http://127.0.0.1:8000/blobs/{probe_track_id}'",
            "secret = os.environ['INTERNAL_SECRET']",
            "def put_with_token(token):",
            "    req = urllib.request.Request(url, data=PAYLOAD, method='PUT', headers={"
            "'X-Internal-Secret': secret, "
            f"'X-Replication-Job': '{probe_job_id}', "
            "'X-Fencing-Token': str(token)"
            "})",
            "    return urllib.request.urlopen(req, timeout=5)",
            # 1. Stale token (1) before file exists -> 409 Replication lease expired, file stays absent (404)
            "try:",
            "    put_with_token(1)",
            "    raise SystemExit('Expected HTTP 409 for stale token (1), but PUT succeeded')",
            "except urllib.error.HTTPError as e:",
            "    body = e.read().decode('utf-8', 'ignore')",
            "    assert e.code == 409, f'Expected 409 for stale token (1), got {e.code}: {body}'",
            "    assert 'Replication lease expired' in body, f'Expected lease-expired 409, got: {body}'",
            "try:",
            "    urllib.request.urlopen(urllib.request.Request(url, headers={'X-Internal-Secret': secret}), timeout=5)",
            "    raise SystemExit('Expected 404 after rejected stale PUT')",
            "except urllib.error.HTTPError as e:",
            "    assert e.code == 404, f'Expected 404 after rejected stale PUT, got {e.code}'",
            # 2. Active token (2) with identical valid bytes -> 201 Created, full GET matches bytes & SHA-256
            "with put_with_token(2) as resp:",
            "    assert resp.status == 201, f'Expected 201 for active token (2), got {resp.status}'",
            "with urllib.request.urlopen(urllib.request.Request(url, headers={'X-Internal-Secret': secret}), timeout=5) as g:",
            "    assert g.status == 200",
            "    data = g.read()",
            "assert data == PAYLOAD, f'GET bytes mismatch: {len(data)} vs {len(PAYLOAD)}'",
            f"assert hashlib.sha256(data).hexdigest() == '{expected_sha256}', 'SHA-256 mismatch'",
            # 3. With identical file already present, stale token (1) is STILL rejected while active token (2) -> 204
            "try:",
            "    put_with_token(1)",
            "    raise SystemExit('Expected HTTP 409 for stale token (1) on existing blob, but PUT succeeded')",
            "except urllib.error.HTTPError as e:",
            "    body = e.read().decode('utf-8', 'ignore')",
            "    assert e.code == 409, f'Expected 409 for stale token (1), got {e.code}: {body}'",
            "    assert 'Replication lease expired' in body, f'Expected lease-expired 409, got: {body}'",
            "with put_with_token(2) as resp2:",
            "    assert resp2.status == 204, f'Expected 204 idempotent PUT for active token (2), got {resp2.status}'",
        ])

        probe_proc = subprocess.run(
            ["docker", "compose", "exec", "-T", "storage", "python", "-c", isolation_probe_script],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert probe_proc.returncode == 0, (
            f"Isolated fencing token test failed on storage: {probe_proc.stderr}"
        )
    finally:
        await conn.execute("DELETE FROM tracks WHERE id = $1;", probe_track_id)
        await conn.close()
        cleanup_script = (
            "from pathlib import Path; "
            f"root = Path('/data'); "
            f"(root / '{probe_track_id}').unlink(missing_ok=True); "
            f"(root / '{probe_track_id}.sha256').unlink(missing_ok=True)"
        )
        subprocess.run(
            ["docker", "compose", "exec", "-T", "storage", "python", "-c", cleanup_script],
            capture_output=True,
            text=True,
            timeout=10,
        )
