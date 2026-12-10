"""
Two-Process Cross-Node Integration & Stock JS Client Recovery Tests on Real PostgreSQL.

Launches two completely independent application node OS processes (Node A and Node B via
`services/app/tests/live_node_runner.py`), each running the unmodified `services.app.main:app`
with its own OS PID, Python interpreter, asyncpg connection pool, NODE_ID, and lifespan,
sharing a real PostgreSQL database (no shared in-process state or shared DB pool):

1. Delivery with automatic stock JS client retry after lost ACK & node switch (TR Sc. 4, 6; testplan.md).
2. Catch-up of a lost last message (#5) via ping on the stock JS client without disconnect (TR Sc. 4, 6; testplan.md).
3. Cross-node authentication, password hash verification & multi-tab sessions (TR Sc. 1; testplan.md).
4. Concurrent first dialog opening & cross-node / multi-tab message delivery (TR Sc. 4; testplan.md).
5. Concurrent duplicate WebSocket sends with identical client_msg_id across Node A & Node B (TR Sc. 4; testplan.md).
6. Exclusion of a node with an expired heartbeat while user session remains fresh (TR Sc. 5, 6; testplan.md).
"""

import asyncio
from contextlib import asynccontextmanager
import inspect
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest
import websockets

from services.app.auth import verify_password

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNNER_PATH = Path(__file__).resolve().parent / "live_node_runner.py"
DRIVER_PATH = Path(__file__).resolve().parent / "js" / "live_session_driver.mjs"
COOKIE_NAME = "session"


def _get_live_pg_dsn() -> str | None:
    raw = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not raw:
        return None
    return re.sub(r"^postgresql\+[a-zA-Z0-9_]+://", "postgresql://", raw)


def _require_node_22() -> None:
    try:
        proc = subprocess.run(["node", "-v"], capture_output=True, text=True, timeout=5)
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        pytest.skip(f"Node.js >= 22 is required for stock JS client live tests: {exc}")
    if proc.returncode != 0:
        pytest.skip(f"Node.js version check failed: {proc.stderr.strip()}")
    version_str = proc.stdout.strip().lstrip("v")
    major = int(version_str.split(".", 1)[0]) if version_str else 0
    if major < 22:
        pytest.skip(f"Node.js >= 22 is required for built-in WebSocket, found v{version_str}")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _ws_connect(ws_url: str, headers: dict[str, str]):
    params = inspect.signature(websockets.connect).parameters
    kwarg_name = "additional_headers" if "additional_headers" in params else "extra_headers"
    return websockets.connect(ws_url, **{kwarg_name: headers}, open_timeout=10, close_timeout=5)


async def _recv_until(ws, predicate, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Timed out waiting for expected WebSocket event")
        data = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
        if predicate(data):
            return data


async def _register_via_http(host: str, login: str, password: str) -> tuple[int, str]:
    async with httpx.AsyncClient(base_url=f"http://{host}", timeout=10.0, trust_env=False) as client:
        resp = await client.post("/api/register", json={"login": login, "password": password})
        assert resp.status_code == 201, f"Register on {host} failed: {resp.status_code} {resp.text}"
        cookie = resp.cookies.get(COOKIE_NAME)
        assert cookie, f"Register on {host} must issue session cookie"
        return resp.json()["user"]["id"], cookie


async def _open_dialog_via_http(host: str, cookie: str, peer_login: str) -> int:
    async with httpx.AsyncClient(base_url=f"http://{host}", timeout=10.0, trust_env=False) as client:
        client.cookies.set(COOKIE_NAME, cookie)
        resp = await client.get("/api/users", params={"login": peer_login})
        assert resp.status_code == 200, f"Dialog open on {host} failed: {resp.status_code} {resp.text}"
        return resp.json()["conversation"]["conversation_id"]


async def _control_get(host: str) -> dict:
    async with httpx.AsyncClient(base_url=f"http://{host}", timeout=5.0, trust_env=False) as client:
        resp = await client.get("/__test_control/state")
        assert resp.status_code == 200, f"Control state failed on {host}: {resp.status_code} {resp.text}"
        return resp.json()


async def _control_post(host: str, path: str, payload: dict | None = None) -> dict:
    async with httpx.AsyncClient(base_url=f"http://{host}", timeout=5.0, trust_env=False) as client:
        resp = await client.post(path, json=payload or {})
        assert resp.status_code == 200, f"Control POST {path} failed on {host}: {resp.status_code} {resp.text}"
        return resp.json()


async def _wait_control(host: str, predicate, timeout: float = 10.0, interval: float = 0.05) -> dict:
    deadline = time.monotonic() + timeout
    last_state = None
    while time.monotonic() < deadline:
        last_state = await _control_get(host)
        if predicate(last_state):
            return last_state
        await asyncio.sleep(interval)
    raise AssertionError(f"Timed out waiting for control condition on {host}; last_state={last_state}")


class StockClientDriver:
    """Async RPC wrapper around the Node.js 22 stock JS client harness."""

    def __init__(self, user_id: int, host: str, cookie: str):
        self._user_id = user_id
        self._host = host
        self._cookie = cookie
        self._proc: asyncio.subprocess.Process | None = None
        self._cmd_id = 0

    async def start_process(self) -> None:
        env = {
            **os.environ,
            "NO_PROXY": "localhost,127.0.0.1,::1",
            "no_proxy": "localhost,127.0.0.1,::1",
            "DRIVER_USER_ID": str(self._user_id),
            "DRIVER_HOST": self._host,
            "DRIVER_COOKIE": self._cookie,
        }
        self._proc = await asyncio.create_subprocess_exec(
            "node",
            str(DRIVER_PATH),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )

    async def call(self, cmd: str, **kwargs) -> dict:
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        self._cmd_id += 1
        req = {"id": self._cmd_id, "cmd": cmd, **kwargs}
        self._proc.stdin.write((json.dumps(req) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()
        raw = await asyncio.wait_for(self._proc.stdout.readline(), timeout=15.0)
        if not raw:
            stderr = (await self._proc.stderr.read()).decode("utf-8", "ignore") if self._proc.stderr else ""
            raise RuntimeError(f"Stock client driver exited unexpectedly while running '{cmd}': {stderr}")
        resp = json.loads(raw.decode("utf-8"))
        assert resp.get("ok"), f"Driver command '{cmd}' failed: {resp}"
        return resp

    async def wait_for(self, conversation_id: int, predicate, timeout: float = 15.0, interval: float = 0.1) -> dict:
        deadline = time.monotonic() + timeout
        last_snap = None
        while time.monotonic() < deadline:
            snap = (await self.call("snapshot", conversation_id=conversation_id))["snapshot"]
            last_snap = snap
            if predicate(snap):
                return snap
            await asyncio.sleep(interval)
        raise AssertionError(f"Timed out waiting for client state; last snapshot={last_snap}")

    async def close(self) -> None:
        if self._proc is None:
            return
        try:
            if self._proc.returncode is None:
                await asyncio.wait_for(self.call("quit"), timeout=5.0)
        except Exception:
            if self._proc.returncode is None:
                self._proc.kill()
        finally:
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=5.0)
            except Exception:
                pass


@asynccontextmanager
async def _two_live_app_nodes(dsn: str):
    """
    Launch two independent application node OS processes (Node A and Node B) on separate localhost
    ports, each with its own OS PID, Python interpreter, and asyncpg pool connected to shared PostgreSQL.
    """
    port_a = _free_port()
    port_b = _free_port()
    suffix = uuid4().hex[:8]
    node_a_id = f"node-a-{suffix}"
    node_b_id = f"node-b-{suffix}"
    host_a = f"127.0.0.1:{port_a}"
    host_b = f"127.0.0.1:{port_b}"

    shared_internal_secret = os.getenv("INTERNAL_SECRET") or f"two-proc-internal-{suffix}-32bytes"
    shared_session_secret = os.getenv("SESSION_SECRET") or f"two-proc-session-{suffix}-32bytes"
    allowed_origins = f"http://{host_a},http://{host_b},http://localhost:{port_a},http://localhost:{port_b}"

    existing_pypath = os.environ.get("PYTHONPATH", "")
    pypath = f"{REPO_ROOT}{os.pathsep}{existing_pypath}" if existing_pypath else str(REPO_ROOT)

    def _make_env(node_id: str, host: str, port: int) -> dict[str, str]:
        env = {
            **os.environ,
            "PYTHONPATH": pypath,
            "NO_PROXY": "localhost,127.0.0.1,::1",
            "no_proxy": "localhost,127.0.0.1,::1",
            "NODE_ID": node_id,
            "NODE_ENDPOINT_URL": f"http://{host}",
            "NODE_PORT": str(port),
            "DATABASE_URL": dsn,
            "INTERNAL_SECRET": shared_internal_secret,
            "SESSION_SECRET": shared_session_secret,
            "ALLOWED_ORIGINS": allowed_origins,
        }
        env.pop("TESTING", None)
        return env

    proc_a = await asyncio.create_subprocess_exec(
        sys.executable,
        str(RUNNER_PATH),
        cwd=str(REPO_ROOT),
        env=_make_env(node_a_id, host_a, port_a),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    proc_b = await asyncio.create_subprocess_exec(
        sys.executable,
        str(RUNNER_PATH),
        cwd=str(REPO_ROOT),
        env=_make_env(node_b_id, host_b, port_b),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    pg_conn: asyncpg.Connection | None = None
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as hc:
            for label, host, expected_nid, proc in (
                ("Node A", host_a, node_a_id, proc_a),
                ("Node B", host_b, node_b_id, proc_b),
            ):
                ready = False
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    if proc.returncode is not None:
                        stderr = (await proc.stderr.read()).decode("utf-8", "ignore") if proc.stderr else ""
                        raise RuntimeError(f"{label} process exited early (code={proc.returncode}): {stderr}")
                    try:
                        r = await hc.get(f"http://{host}/health")
                        if r.status_code == 200:
                            body = r.json()
                            if body.get("node_id") == expected_nid and body.get("db_connected") is True:
                                ready = True
                                break
                    except Exception:
                        pass
                    await asyncio.sleep(0.1)
                assert ready, f"{label} process at {host} did not become healthy with PostgreSQL within 15s"

        state_a = await _control_get(host_a)
        state_b = await _control_get(host_b)
        assert state_a["pid"] != state_b["pid"], "Node A and Node B must run in distinct OS processes"
        assert state_a["pid"] != os.getpid() and state_b["pid"] != os.getpid(), (
            "Node A and Node B must be separate from the pytest process"
        )

        pg_conn = await asyncpg.connect(dsn)
        yield (
            {"node_id": node_a_id, "host": host_a, "port": port_a, "pid": state_a["pid"]},
            {"node_id": node_b_id, "host": host_b, "port": port_b, "pid": state_b["pid"]},
            pg_conn,
        )
    finally:
        for host, proc in ((host_a, proc_a), (host_b, proc_b)):
            if proc.returncode is None:
                try:
                    await _control_post(host, "/__test_control/shutdown")
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except Exception:
                    if proc.returncode is None:
                        proc.terminate()
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=5.0)
                        except Exception:
                            proc.kill()
                            await proc.wait()

        cleanup_conn = pg_conn
        opened_cleanup = False
        try:
            if cleanup_conn is None or cleanup_conn.is_closed():
                cleanup_conn = await asyncpg.connect(dsn)
                opened_cleanup = True
            await cleanup_conn.execute(
                "DELETE FROM node_registry WHERE node_id = ANY($1::text[]);",
                [node_a_id, node_b_id],
            )
        finally:
            if cleanup_conn is not None and not cleanup_conn.is_closed():
                await cleanup_conn.close()
            if pg_conn is not None and not opened_cleanup and not pg_conn.is_closed():
                await pg_conn.close()


@pytest.mark.asyncio
async def test_live_postgres_stock_client_auto_retry_after_lost_ack_across_nodes():
    """
    Two independent app node processes (A, B) + shared PostgreSQL + unmodified stock JS client
    (docs/testplan.md ТС 4, 6):
    1. Alice connects to Node A (stock JS client), Bob stays connected to Node B via WS.
       Dialog already has messages seq=1, seq=2 (last_seq=2).
    2. Alice sends message #3 via Node A; DB commits seq=3, but ACK is dropped and WS closes.
    3. Stock client automatically reconnects to Node B and ITSELF resends with the same client_msg_id.
    4. Node B returns original seq=3; DB keeps exactly 1 row for message #3 (last_seq=3).
    5. Next new message sent via client gets seq=4 without any gap.
    """
    dsn = _get_live_pg_dsn()
    if not dsn:
        pytest.skip("PostgreSQL not configured (set TEST_DATABASE_URL or DATABASE_URL)")
    _require_node_22()

    suffix = uuid4().hex[:8]
    created_user_ids: list[int] = []
    driver: StockClientDriver | None = None

    async with _two_live_app_nodes(dsn) as (node_a, node_b, conn):
        try:
            alice_login = f"retry_alice_{suffix}"
            bob_login = f"retry_bob_{suffix}"
            alice_id, alice_cookie = await _register_via_http(node_a["host"], alice_login, "Pass123!")
            bob_id, bob_cookie = await _register_via_http(node_b["host"], bob_login, "Pass123!")
            created_user_ids.extend([alice_id, bob_id])
            conv_id = await _open_dialog_via_http(node_a["host"], alice_cookie, bob_login)

            bob_headers = {
                "Origin": f"http://{node_b['host']}",
                "Cookie": f"{COOKIE_NAME}={bob_cookie}",
            }

            # Keep Bob connected to Node B throughout the scenario
            async with _ws_connect(f"ws://{node_b['host']}/ws", bob_headers) as bob_ws:
                await _recv_until(bob_ws, lambda ev: ev.get("type") == "dialog_sync")

                driver = StockClientDriver(alice_id, node_a["host"], alice_cookie)
                await driver.start_process()

                await driver.call("start", conversation_id=conv_id)
                await driver.wait_for(
                    conv_id,
                    lambda s: s["state"] == "open"
                    and any(
                        e["dir"] == "in" and e["data"] and e["data"].get("type") == "dialog_sync"
                        for e in s["wireLog"]
                    ),
                )
                await driver.call("open_conversation", conversation_id=conv_id)
                await driver.wait_for(conv_id, lambda s: s["conv"] is not None and s["conv"]["loaded"])

                # Establish initial last_seq=2 (messages #1 and #2 delivered to Bob on Node B)
                msg1_text = f"Начальное сообщение #1 ({suffix})"
                msg2_text = f"Начальное сообщение #2 ({suffix})"
                for expected_seq, text in ((1, msg1_text), (2, msg2_text)):
                    await driver.call("send_text", conversation_id=conv_id, text=text)
                    await driver.wait_for(
                        conv_id,
                        lambda s, seq=expected_seq: s["conv"]["windowEnd"] == seq
                        and len(s["conv"]["pending"]) == 0,
                        timeout=10.0,
                    )
                    bob_msg = await _recv_until(
                        bob_ws,
                        lambda ev, seq=expected_seq: ev.get("type") == "message"
                        and ev.get("conversation_id") == conv_id
                        and ev.get("seq") == seq,
                    )
                    assert bob_msg["payload"]["text"] == text

                initial_last_seq = await conn.fetchval(
                    "SELECT last_seq FROM conversations WHERE id = $1;",
                    conv_id,
                )
                assert initial_last_seq == 2, f"Expected initial last_seq=2, got {initial_last_seq}"

                # Arm ACK drop on Process A (for message #3) and route automatic reconnect to Process B
                await _control_post(node_a["host"], "/__test_control/drop_next_ack")
                await driver.call("set_failover_host", host=node_b["host"])

                msg3_text = f"Третье сообщение с потерянным ACK ({suffix})"
                send_resp = await driver.call("send_text", conversation_id=conv_id, text=msg3_text)
                pending_items = send_resp["snapshot"]["conv"]["pending"]
                assert len(pending_items) == 1
                lost_ack_client_msg_id = pending_items[0]["clientMsgId"]

                # Wait until Process A committed seq=3 to PostgreSQL and dropped the ACK frame
                state_a = await _wait_control(node_a["host"], lambda st: st["dropped_ack"] is not None)
                assert state_a["dropped_ack"]["client_msg_id"] == lost_ack_client_msg_id
                assert state_a["dropped_ack"]["seq"] == 3

                # Confirm Bob on Process B received seq=3 and DB saved exactly 1 row for seq=3
                bob_msg3 = await _recv_until(
                    bob_ws,
                    lambda ev: ev.get("type") == "message"
                    and ev.get("conversation_id") == conv_id
                    and ev.get("seq") == 3,
                )
                assert bob_msg3["payload"]["text"] == msg3_text

                rows_after_drop = await conn.fetch(
                    "SELECT seq, client_msg_id FROM messages WHERE conversation_id = $1 ORDER BY seq ASC;",
                    conv_id,
                )
                assert [r["seq"] for r in rows_after_drop] == [1, 2, 3]
                assert str(rows_after_drop[2]["client_msg_id"]) == lost_ack_client_msg_id

                # Do NOT call send_text again — wait for the stock client ITSELF to reconnect to Process B,
                # automatically retransmit with the exact same client_msg_id, and receive ACK seq=3.
                snap_after_retry = await driver.wait_for(
                    conv_id,
                    lambda s: s["host"] == node_b["host"]
                    and s["state"] == "open"
                    and any(
                        e["dir"] == "in"
                        and e["host"] == node_b["host"]
                        and e["data"]
                        and e["data"].get("type") == "ack"
                        and e["data"].get("client_msg_id") == lost_ack_client_msg_id
                        for e in s["wireLog"]
                    )
                    and len(s["conv"]["pending"]) == 0,
                    timeout=15.0,
                )

                wire = snap_after_retry["wireLog"]
                acks_for_msg3_from_a = [
                    e for e in wire
                    if e["dir"] == "in" and e["host"] == node_a["host"]
                    and e["data"] and e["data"].get("type") == "ack"
                    and e["data"].get("client_msg_id") == lost_ack_client_msg_id
                ]
                assert acks_for_msg3_from_a == [], (
                    f"Client must not receive ACK for msg #3 from Node A, got {acks_for_msg3_from_a}"
                )

                retries_to_b = [
                    e for e in wire
                    if e["dir"] == "out" and e["host"] == node_b["host"]
                    and e["data"] and e["data"].get("type") == "send_message"
                    and e["data"].get("client_msg_id") == lost_ack_client_msg_id
                ]
                assert len(retries_to_b) >= 1, (
                    f"Stock client did not automatically retry send_message with client_msg_id={lost_ack_client_msg_id} "
                    f"on Node B; wireLog={wire}"
                )

                acks_from_b = [
                    e["data"] for e in wire
                    if e["dir"] == "in" and e["host"] == node_b["host"]
                    and e["data"] and e["data"].get("type") == "ack"
                    and e["data"].get("client_msg_id") == lost_ack_client_msg_id
                ]
                assert len(acks_from_b) >= 1 and all(a["seq"] == 3 for a in acks_from_b), (
                    f"Expected ACK seq=3 from Node B for retried message, got {acks_from_b}"
                )

                # Verify PostgreSQL still has exactly 1 row for msg #3 (total 3 rows) and last_seq == 3
                rows_after_retry = await conn.fetch(
                    "SELECT seq, client_msg_id, payload->>'text' AS text FROM messages WHERE conversation_id = $1 ORDER BY seq ASC;",
                    conv_id,
                )
                last_seq_after_retry = await conn.fetchval(
                    "SELECT last_seq FROM conversations WHERE id = $1;",
                    conv_id,
                )
                assert [(r["seq"], r["text"]) for r in rows_after_retry] == [
                    (1, msg1_text),
                    (2, msg2_text),
                    (3, msg3_text),
                ]
                assert str(rows_after_retry[2]["client_msg_id"]) == lost_ack_client_msg_id
                assert last_seq_after_retry == 3

                # Next new message MUST get seq=4 without any gap and reach Bob on Process B
                msg4_text = f"Четвёртое сообщение без пропуска ({suffix})"
                await driver.call("send_text", conversation_id=conv_id, text=msg4_text)
                snap_after_fourth = await driver.wait_for(
                    conv_id,
                    lambda s: len(s["conv"]["messages"]) == 4 and len(s["conv"]["pending"]) == 0,
                    timeout=10.0,
                )
                bob_msg4 = await _recv_until(
                    bob_ws,
                    lambda ev: ev.get("type") == "message"
                    and ev.get("conversation_id") == conv_id
                    and ev.get("seq") == 4,
                )
                assert bob_msg4["payload"]["text"] == msg4_text

                assert [(m["seq"], m["payload"]["text"]) for m in snap_after_fourth["conv"]["messages"]] == [
                    (1, msg1_text),
                    (2, msg2_text),
                    (3, msg3_text),
                    (4, msg4_text),
                ]
                final_rows = await conn.fetch(
                    "SELECT seq, payload->>'text' AS text FROM messages WHERE conversation_id = $1 ORDER BY seq ASC;",
                    conv_id,
                )
                final_last_seq = await conn.fetchval(
                    "SELECT last_seq FROM conversations WHERE id = $1;",
                    conv_id,
                )
                assert [(r["seq"], r["text"]) for r in final_rows] == [
                    (1, msg1_text),
                    (2, msg2_text),
                    (3, msg3_text),
                    (4, msg4_text),
                ]
                assert final_last_seq == 4
        finally:
            if driver is not None:
                await driver.close()
            if created_user_ids:
                await conn.execute("DELETE FROM users WHERE id = ANY($1::int[]);", created_user_ids)


@pytest.mark.asyncio
async def test_live_postgres_stock_client_catches_up_lost_last_message_via_ping():
    """
    Two independent app node processes (A, B) + shared PostgreSQL + unmodified stock JS client
    (docs/testplan.md ТС 4, 6):
    1. Alice connects to Node A; Bob's stock JS client connects to Node B with dialog open (msgs 1..4).
    2. Alice sends msg #5 and receives ACK on Node A.
    3. Inter-node delivery A -> B fails ONLY for msg #5 (503 injected and recorded on Process B).
    4. Bob's WebSocket remains open and no msg #6 is sent.
    5. On the next ping, Bob's stock client observes last_seq=5, automatically sends sync(since_seq=4),
       receives a history frame containing msg #5, updates known_seq=5, and displays msg #5 once.
    6. A follow-up ping reconciliation produces zero duplicates.
    """
    dsn = _get_live_pg_dsn()
    if not dsn:
        pytest.skip("PostgreSQL not configured (set TEST_DATABASE_URL or DATABASE_URL)")
    _require_node_22()

    suffix = uuid4().hex[:8]
    created_user_ids: list[int] = []
    bob_driver: StockClientDriver | None = None

    async with _two_live_app_nodes(dsn) as (node_a, node_b, conn):
        try:
            alice_login = f"catchup_alice_{suffix}"
            bob_login = f"catchup_bob_{suffix}"
            alice_id, alice_cookie = await _register_via_http(node_a["host"], alice_login, "Pass123!")
            bob_id, bob_cookie = await _register_via_http(node_b["host"], bob_login, "Pass123!")
            created_user_ids.extend([alice_id, bob_id])
            conv_id = await _open_dialog_via_http(node_a["host"], alice_cookie, bob_login)

            # Start Bob's stock JS client on Process B and open the conversation
            bob_driver = StockClientDriver(bob_id, node_b["host"], bob_cookie)
            await bob_driver.start_process()
            await bob_driver.call("start", conversation_id=conv_id)
            await bob_driver.wait_for(
                conv_id,
                lambda s: s["state"] == "open"
                and any(e["dir"] == "in" and e["data"] and e["data"].get("type") == "dialog_sync" for e in s["wireLog"]),
            )
            await bob_driver.call("open_conversation", conversation_id=conv_id)
            await bob_driver.wait_for(conv_id, lambda s: s["conv"] is not None and s["conv"]["loaded"])

            # Connect Alice to Process A and send messages #1..#4
            alice_headers = {
                "Origin": f"http://{node_a['host']}",
                "Cookie": f"{COOKIE_NAME}={alice_cookie}",
            }
            async with _ws_connect(f"ws://{node_a['host']}/ws", alice_headers) as alice_ws:
                await _recv_until(alice_ws, lambda ev: ev.get("type") == "dialog_sync")

                expected_texts = [f"Сообщение #{i} ({suffix})" for i in range(1, 6)]
                for idx in range(4):
                    mid = str(uuid4())
                    await alice_ws.send(json.dumps({
                        "type": "send_message",
                        "client_msg_id": mid,
                        "conversation_id": conv_id,
                        "kind": "text",
                        "payload": {"text": expected_texts[idx]},
                    }))
                    ack = await _recv_until(
                        alice_ws,
                        lambda ev, m=mid: ev.get("type") == "ack" and ev.get("client_msg_id") == m,
                    )
                    assert ack["seq"] == idx + 1

                # Confirm Bob's stock client received #1..#4 live over its open WS on Process B
                snap_1_4 = await bob_driver.wait_for(
                    conv_id,
                    lambda s: s["conv"]["windowEnd"] == 4 and len(s["conv"]["messages"]) == 4,
                    timeout=10.0,
                )
                assert [m["seq"] for m in snap_1_4["conv"]["messages"]] == [1, 2, 3, 4]
                assert all(ev["event"] != "close" for ev in snap_1_4["socketHistory"])

                # Inject and record inter-node delivery failure ONLY for message #5 on Process B
                await _control_post(
                    node_b["host"],
                    "/__test_control/fail_deliver",
                    {"conversation_id": conv_id, "seq": 5},
                )

                msg5_id = str(uuid4())
                await alice_ws.send(json.dumps({
                    "type": "send_message",
                    "client_msg_id": msg5_id,
                    "conversation_id": conv_id,
                    "kind": "text",
                    "payload": {"text": expected_texts[4]},
                }))
                ack5 = await _recv_until(
                    alice_ws,
                    lambda ev: ev.get("type") == "ack" and ev.get("client_msg_id") == msg5_id,
                )
                assert ack5["seq"] == 5

                # Confirm the exact A -> B delivery error for #5 was triggered and recorded in Process B
                state_b = await _wait_control(
                    node_b["host"],
                    lambda st: len(st["failed_deliveries"]) >= 1,
                )
                assert state_b["failed_deliveries"] == [{
                    "conversation_id": conv_id,
                    "seq": 5,
                    "status": 503,
                }]

                # Give any stray frames a brief moment; Bob's WS must stay open and still miss #5
                await asyncio.sleep(0.3)
                snap_before_ping = (await bob_driver.call("snapshot", conversation_id=conv_id))["snapshot"]
                assert snap_before_ping["state"] == "open"
                assert all(ev["event"] != "close" for ev in snap_before_ping["socketHistory"]), (
                    f"Bob's WebSocket must remain open, got socketHistory={snap_before_ping['socketHistory']}"
                )
                assert [m["seq"] for m in snap_before_ping["conv"]["messages"]] == [1, 2, 3, 4], (
                    "Bob should not have message #5 before ping reconciliation"
                )
                sync_count_before_ping = sum(
                    1 for e in snap_before_ping["wireLog"]
                    if e["dir"] == "out" and e["data"] and e["data"].get("type") == "sync"
                )
                dialog_sync_count_before = sum(
                    1 for e in snap_before_ping["wireLog"]
                    if e["dir"] == "in" and e["data"] and e["data"].get("type") == "dialog_sync"
                )
                history_count_before_ping = sum(
                    1 for e in snap_before_ping["wireLog"]
                    if e["dir"] == "in" and e["data"] and e["data"].get("type") == "history"
                )

                # Trigger the next ping on Bob's stock client (no message #6 is ever sent!)
                await bob_driver.call("ping", conversation_id=conv_id)
                snap_after_ping = await bob_driver.wait_for(
                    conv_id,
                    lambda s: s["conv"]["windowEnd"] == 5 and len(s["conv"]["messages"]) == 5,
                    timeout=10.0,
                )

                # Verify Bob's stock client itself learned last_seq=5 via dialog_sync, requested since_seq=4,
                # received a history frame containing message #5, and updated known_seq=5 in its Store model.
                wire_after_ping = snap_after_ping["wireLog"]
                new_dialog_syncs = [
                    e["data"] for e in wire_after_ping
                    if e["dir"] == "in" and e["data"] and e["data"].get("type") == "dialog_sync"
                ][dialog_sync_count_before:]
                assert any(
                    any(d["conversation_id"] == conv_id and d["last_seq"] == 5 for d in ds["dialogs"])
                    for ds in new_dialog_syncs
                ), f"Expected dialog_sync with last_seq=5 after ping, got {new_dialog_syncs}"

                new_sync_requests = [
                    e["data"] for e in wire_after_ping
                    if e["dir"] == "out" and e["data"] and e["data"].get("type") == "sync"
                ][sync_count_before_ping:]
                assert any(
                    req.get("conversation_id") == conv_id and req.get("since_seq") == 4
                    for req in new_sync_requests
                ), f"Expected stock client to request sync(since_seq=4), got {new_sync_requests}"

                new_history_frames = [
                    e["data"] for e in wire_after_ping
                    if e["dir"] == "in" and e["data"] and e["data"].get("type") == "history"
                ][history_count_before_ping:]
                assert any(
                    h.get("conversation_id") == conv_id
                    and any(
                        m.get("seq") == 5 and (m.get("payload") or {}).get("text") == expected_texts[4]
                        for m in (h.get("messages") or [])
                    )
                    for h in new_history_frames
                ), f"Expected incoming history frame containing message #5, got {new_history_frames}"

                assert snap_after_ping["conv"]["knownSeq"] == 5, (
                    f"Expected known_seq=5 in client model after history sync, got {snap_after_ping['conv']['knownSeq']}"
                )
                assert [(m["seq"], m["payload"]["text"]) for m in snap_after_ping["conv"]["timeline"]] == [
                    (i + 1, expected_texts[i]) for i in range(5)
                ]
                assert all(ev["event"] != "close" for ev in snap_after_ping["socketHistory"])

                # Trigger one more ping reconciliation and confirm zero duplicates, known_seq=5, and no #6
                ds_before_second_ping = sum(
                    1 for e in snap_after_ping["wireLog"]
                    if e["dir"] == "in" and e["data"] and e["data"].get("type") == "dialog_sync"
                )
                await bob_driver.call("ping", conversation_id=conv_id)
                snap_after_second_ping = await bob_driver.wait_for(
                    conv_id,
                    lambda s: sum(
                        1 for e in s["wireLog"]
                        if e["dir"] == "in" and e["data"] and e["data"].get("type") == "dialog_sync"
                    ) > ds_before_second_ping,
                    timeout=10.0,
                )

                assert snap_after_second_ping["conv"]["knownSeq"] == 5
                assert [(m["seq"], m["payload"]["text"]) for m in snap_after_second_ping["conv"]["timeline"]] == [
                    (i + 1, expected_texts[i]) for i in range(5)
                ]
                assert all(ev["event"] != "close" for ev in snap_after_second_ping["socketHistory"])

                final_last_seq = await conn.fetchval(
                    "SELECT last_seq FROM conversations WHERE id = $1;",
                    conv_id,
                )
                assert final_last_seq == 5, "No message #6 should have been sent"
        finally:
            if bob_driver is not None:
                await bob_driver.close()
            if created_user_ids:
                await conn.execute("DELETE FROM users WHERE id = ANY($1::int[]);", created_user_ids)


@pytest.mark.asyncio
async def test_live_postgres_cross_node_auth_cookie_and_sessions():
    """
    Cross-node authentication, password hash verification & multi-session tracking across
    two independent app node OS processes (docs/testplan.md ТС 1):
    1. Register a user via Process A; verify password against stored PostgreSQL hash using stock verify_password.
    2. Use the session cookie issued by Process A against Process B (/music and /api/conversations) and confirm
       Process B resolves the exact same user ID.
    3. Open two WebSocket tabs with that cookie (on A and B) plus a separate password login via Process B
       with a 3rd WebSocket; verify PostgreSQL `sessions` holds 3 distinct connection_id rows for the same user_id.
    """
    dsn = _get_live_pg_dsn()
    if not dsn:
        pytest.skip("PostgreSQL not configured (set TEST_DATABASE_URL or DATABASE_URL)")

    suffix = uuid4().hex[:8]
    login = f"auth_xnode_{suffix}"
    password = f"StrongPass_{suffix}!"
    created_user_ids: list[int] = []

    async with _two_live_app_nodes(dsn) as (node_a, node_b, conn):
        try:
            async with (
                httpx.AsyncClient(base_url=f"http://{node_a['host']}", timeout=10.0, trust_env=False) as client_a,
                httpx.AsyncClient(base_url=f"http://{node_b['host']}", timeout=10.0, trust_env=False) as client_b,
                httpx.AsyncClient(base_url=f"http://{node_b['host']}", timeout=10.0, trust_env=False) as browser2_b,
            ):
                # 1. Register via Process A
                reg = await client_a.post("/api/register", json={"login": login, "password": password})
                assert reg.status_code == 201, f"Register on A failed: {reg.status_code} {reg.text}"
                user_id = reg.json()["user"]["id"]
                created_user_ids.append(user_id)
                cookie_a = reg.cookies.get(COOKIE_NAME)
                assert cookie_a, "Node A must issue a signed session cookie on registration"

                # Verify password hash in PostgreSQL using the stock verifier
                user_row = await conn.fetchrow(
                    "SELECT id, login, password_hash FROM users WHERE id = $1;",
                    user_id,
                )
                assert user_row is not None and user_row["login"] == login
                assert password not in user_row["password_hash"]
                assert verify_password(password, user_row["password_hash"]) is True
                assert verify_password("wrong-password", user_row["password_hash"]) is False

                # 2. Access Process B with Process A's cookie and confirm exact user ID
                client_b.cookies.set(COOKIE_NAME, cookie_a)
                music_b = await client_b.get("/music", follow_redirects=False)
                assert music_b.status_code == 200, f"Node B rejected cookie from Node A: {music_b.status_code}"
                assert f'data-user-id="{user_id}"' in music_b.text, (
                    f"Node B page must resolve user_id={user_id} from Node A's cookie"
                )
                assert f'data-user-login="{login}"' in music_b.text
                convs_b = await client_b.get("/api/conversations")
                assert convs_b.status_code == 200

                # Separate browser login via Process B using password
                login_b = await browser2_b.post("/api/login", json={"login": login, "password": password})
                assert login_b.status_code == 200
                assert login_b.json()["user"]["id"] == user_id
                cookie_b2 = login_b.cookies.get(COOKIE_NAME)
                assert cookie_b2

                # 3. Open 2 WebSocket tabs (same cookie) + 3rd WebSocket (separate browser login)
                ws1_headers = {"Origin": f"http://{node_a['host']}", "Cookie": f"{COOKIE_NAME}={cookie_a}"}
                ws2_headers = {"Origin": f"http://{node_b['host']}", "Cookie": f"{COOKIE_NAME}={cookie_a}"}
                ws3_headers = {"Origin": f"http://{node_b['host']}", "Cookie": f"{COOKIE_NAME}={cookie_b2}"}

                async with (
                    _ws_connect(f"ws://{node_a['host']}/ws", ws1_headers) as ws_tab1,
                    _ws_connect(f"ws://{node_b['host']}/ws", ws2_headers) as ws_tab2,
                    _ws_connect(f"ws://{node_b['host']}/ws", ws3_headers) as ws_browser2,
                ):
                    await asyncio.gather(
                        _recv_until(ws_tab1, lambda ev: ev.get("type") == "dialog_sync"),
                        _recv_until(ws_tab2, lambda ev: ev.get("type") == "dialog_sync"),
                        _recv_until(ws_browser2, lambda ev: ev.get("type") == "dialog_sync"),
                    )

                    session_rows = await conn.fetch(
                        "SELECT connection_id, user_id, node_id FROM sessions WHERE user_id = $1;",
                        user_id,
                    )
                    assert len(session_rows) == 3, (
                        f"Expected 3 active WS sessions for user {user_id}, found {len(session_rows)}: {session_rows}"
                    )
                    conn_ids = {r["connection_id"] for r in session_rows}
                    assert len(conn_ids) == 3, f"All 3 WS sessions must have distinct connection_id, got {conn_ids}"
                    assert {r["user_id"] for r in session_rows} == {user_id}
                    assert {r["node_id"] for r in session_rows} == {node_a["node_id"], node_b["node_id"]}
        finally:
            if created_user_ids:
                await conn.execute("DELETE FROM users WHERE id = ANY($1::int[]);", created_user_ids)


@pytest.mark.asyncio
async def test_live_postgres_concurrent_dialog_open_and_multitab_delivery():
    """
    Concurrent first dialog opening + multi-tab & cross-process /internal/deliver check
    (docs/testplan.md ТС 4):
    1. Alice (via Process A) and Bob (via Process B) simultaneously open their dialog for the first time.
    2. PostgreSQL contains exactly 1 conversation row for the pair and both responses return its ID.
    3. Alice opens 2 tabs on Process A while Bob is connected to Process B.
    4. Alice sends a message from Tab 1; verify POST /internal/deliver is recorded on Process B and
       both Bob's WS event and Alice Tab 2's WS event match the seq stored in PostgreSQL `messages`.
    """
    dsn = _get_live_pg_dsn()
    if not dsn:
        pytest.skip("PostgreSQL not configured (set TEST_DATABASE_URL or DATABASE_URL)")

    suffix = uuid4().hex[:8]
    alice_login = f"dlg_alice_{suffix}"
    bob_login = f"dlg_bob_{suffix}"
    created_user_ids: list[int] = []

    async with _two_live_app_nodes(dsn) as (node_a, node_b, conn):
        try:
            async with (
                httpx.AsyncClient(base_url=f"http://{node_a['host']}", timeout=10.0, trust_env=False) as alice_http,
                httpx.AsyncClient(base_url=f"http://{node_b['host']}", timeout=10.0, trust_env=False) as bob_http,
            ):
                reg_a = await alice_http.post("/api/register", json={"login": alice_login, "password": "Pass123!"})
                reg_b = await bob_http.post("/api/register", json={"login": bob_login, "password": "Pass123!"})
                assert reg_a.status_code == 201 and reg_b.status_code == 201
                alice_id = reg_a.json()["user"]["id"]
                bob_id = reg_b.json()["user"]["id"]
                created_user_ids.extend([alice_id, bob_id])
                alice_cookie = reg_a.cookies.get(COOKIE_NAME)
                bob_cookie = reg_b.cookies.get(COOKIE_NAME)

                # 1. Simultaneously open the dialog for the first time via Process A and Process B
                barrier = asyncio.Barrier(2)

                async def open_from(client: httpx.AsyncClient, peer_login: str):
                    await barrier.wait()
                    return await client.get("/api/users", params={"login": peer_login})

                resp_a, resp_b = await asyncio.gather(
                    open_from(alice_http, bob_login),
                    open_from(bob_http, alice_login),
                )
                assert resp_a.status_code == 200 and resp_b.status_code == 200
                conv_id_a = resp_a.json()["conversation"]["conversation_id"]
                conv_id_b = resp_b.json()["conversation"]["conversation_id"]
                assert conv_id_a == conv_id_b, f"Concurrent dialog open returned different IDs: {conv_id_a} vs {conv_id_b}"

                u1, u2 = sorted((alice_id, bob_id))
                conv_rows = await conn.fetch(
                    "SELECT id FROM conversations WHERE LEAST(user1_id, user2_id) = $1 AND GREATEST(user1_id, user2_id) = $2;",
                    u1,
                    u2,
                )
                assert len(conv_rows) == 1 and conv_rows[0]["id"] == conv_id_a
                conv_id = conv_id_a

                # 2. Connect Alice Tab 1 & Tab 2 on Process A, Bob on Process B
                alice_headers = {"Origin": f"http://{node_a['host']}", "Cookie": f"{COOKIE_NAME}={alice_cookie}"}
                bob_headers = {"Origin": f"http://{node_b['host']}", "Cookie": f"{COOKIE_NAME}={bob_cookie}"}

                async with (
                    _ws_connect(f"ws://{node_a['host']}/ws", alice_headers) as alice_tab1,
                    _ws_connect(f"ws://{node_a['host']}/ws", alice_headers) as alice_tab2,
                    _ws_connect(f"ws://{node_b['host']}/ws", bob_headers) as bob_ws,
                ):
                    await asyncio.gather(
                        _recv_until(alice_tab1, lambda ev: ev.get("type") == "dialog_sync"),
                        _recv_until(alice_tab2, lambda ev: ev.get("type") == "dialog_sync"),
                        _recv_until(bob_ws, lambda ev: ev.get("type") == "dialog_sync"),
                    )

                    msg_id = str(uuid4())
                    msg_text = f"Доставка во вкладку и на другой узел ({suffix})"
                    await alice_tab1.send(json.dumps({
                        "type": "send_message",
                        "client_msg_id": msg_id,
                        "conversation_id": conv_id,
                        "kind": "text",
                        "payload": {"text": msg_text},
                    }))

                    ack, tab2_msg, bob_msg = await asyncio.gather(
                        _recv_until(alice_tab1, lambda ev: ev.get("type") == "ack" and ev.get("client_msg_id") == msg_id),
                        _recv_until(alice_tab2, lambda ev: ev.get("type") == "message" and ev.get("conversation_id") == conv_id),
                        _recv_until(bob_ws, lambda ev: ev.get("type") == "message" and ev.get("conversation_id") == conv_id),
                    )

                    db_row = await conn.fetchrow(
                        "SELECT seq, payload->>'text' AS text FROM messages WHERE conversation_id = $1 AND client_msg_id = $2;",
                        conv_id,
                        UUID(msg_id),
                    )
                    assert db_row is not None
                    assert ack["seq"] == db_row["seq"] == tab2_msg["seq"] == bob_msg["seq"] == 1
                    assert db_row["text"] == tab2_msg["payload"]["text"] == bob_msg["payload"]["text"] == msg_text

                    # Confirm POST /internal/deliver was received by Process B for this message
                    state_b = await _control_get(node_b["host"])
                    matching_delivers = [
                        d for d in state_b["deliveries"]
                        if d["conversation_id"] == conv_id and d["seq"] == db_row["seq"]
                    ]
                    assert len(matching_delivers) == 1, (
                        f"Expected 1 POST /internal/deliver on Node B for seq=1, got {state_b['deliveries']}"
                    )
        finally:
            if created_user_ids:
                await conn.execute("DELETE FROM users WHERE id = ANY($1::int[]);", created_user_ids)


@pytest.mark.asyncio
async def test_live_postgres_concurrent_duplicate_ws_across_nodes():
    """
    Concurrent duplicate WebSocket sends across two independent app node processes (docs/testplan.md ТС 4):
    - Two WebSocket sessions of the same sender connected to Process A and Process B simultaneously
      send identical text with the exact same client_msg_id into an empty dialog.
    - Both WebSockets receive ACK with seq=1; PostgreSQL holds 1 row in `messages` and last_seq=1.
    """
    dsn = _get_live_pg_dsn()
    if not dsn:
        pytest.skip("PostgreSQL not configured (set TEST_DATABASE_URL or DATABASE_URL)")

    suffix = uuid4().hex[:8]
    created_user_ids: list[int] = []

    async with _two_live_app_nodes(dsn) as (node_a, node_b, conn):
        try:
            alice_login = f"dupws_alice_{suffix}"
            bob_login = f"dupws_bob_{suffix}"
            alice_id, alice_cookie = await _register_via_http(node_a["host"], alice_login, "Pass123!")
            bob_id, _ = await _register_via_http(node_b["host"], bob_login, "Pass123!")
            created_user_ids.extend([alice_id, bob_id])
            conv_id = await _open_dialog_via_http(node_a["host"], alice_cookie, bob_login)

            headers_a = {"Origin": f"http://{node_a['host']}", "Cookie": f"{COOKIE_NAME}={alice_cookie}"}
            headers_b = {"Origin": f"http://{node_b['host']}", "Cookie": f"{COOKIE_NAME}={alice_cookie}"}

            shared_msg_id = str(uuid4())
            shared_text = f"Одновременный дубль через A и B ({suffix})"
            frame = json.dumps({
                "type": "send_message",
                "client_msg_id": shared_msg_id,
                "conversation_id": conv_id,
                "kind": "text",
                "payload": {"text": shared_text},
            })

            async with (
                _ws_connect(f"ws://{node_a['host']}/ws", headers_a) as ws_a,
                _ws_connect(f"ws://{node_b['host']}/ws", headers_b) as ws_b,
            ):
                await asyncio.gather(
                    _recv_until(ws_a, lambda ev: ev.get("type") == "dialog_sync"),
                    _recv_until(ws_b, lambda ev: ev.get("type") == "dialog_sync"),
                )

                barrier = asyncio.Barrier(2)

                async def send_and_wait_ack(ws):
                    await barrier.wait()
                    await ws.send(frame)
                    return await _recv_until(
                        ws,
                        lambda ev: ev.get("type") == "ack" and ev.get("client_msg_id") == shared_msg_id,
                    )

                ack_a, ack_b = await asyncio.gather(
                    send_and_wait_ack(ws_a),
                    send_and_wait_ack(ws_b),
                )

                assert ack_a["seq"] == 1 and ack_b["seq"] == 1, (
                    f"Both concurrent duplicate WS attempts must return ACK seq=1, got A={ack_a}, B={ack_b}"
                )

                rows = await conn.fetch(
                    "SELECT seq, client_msg_id, payload->>'text' AS text FROM messages WHERE conversation_id = $1;",
                    conv_id,
                )
                last_seq = await conn.fetchval(
                    "SELECT last_seq FROM conversations WHERE id = $1;",
                    conv_id,
                )
                assert len(rows) == 1, f"Expected exactly 1 message row in PostgreSQL, got {rows}"
                assert rows[0]["seq"] == 1
                assert str(rows[0]["client_msg_id"]) == shared_msg_id
                assert rows[0]["text"] == shared_text
                assert last_seq == 1
        finally:
            if created_user_ids:
                await conn.execute("DELETE FROM users WHERE id = ANY($1::int[]);", created_user_ids)


@pytest.mark.asyncio
async def test_live_postgres_expired_node_heartbeat_skips_deliver():
    """
    Exclusion of a node process with an expired heartbeat while user session stays fresh
    (docs/testplan.md ТС 5, 6):
    1. Control send before expiry: Alice (on Process A) sends msg #1 -> Process B receives
       POST /internal/deliver and Bob gets msg #1.
    2. Suppress Process B heartbeats and expire ONLY Process B's `last_heartbeat` in PostgreSQL
       (>15s ago) while Bob's session in `sessions` remains fresh.
    3. Alice sends msg #2 on Process A -> Process A confirms with ACK seq=2, and Process B receives
       ZERO POST /internal/deliver calls for seq=2 while Bob's session row is still fresh.
    """
    dsn = _get_live_pg_dsn()
    if not dsn:
        pytest.skip("PostgreSQL not configured (set TEST_DATABASE_URL or DATABASE_URL)")

    suffix = uuid4().hex[:8]
    created_user_ids: list[int] = []

    async with _two_live_app_nodes(dsn) as (node_a, node_b, conn):
        try:
            alice_login = f"hb_alice_{suffix}"
            bob_login = f"hb_bob_{suffix}"
            alice_id, alice_cookie = await _register_via_http(node_a["host"], alice_login, "Pass123!")
            bob_id, bob_cookie = await _register_via_http(node_b["host"], bob_login, "Pass123!")
            created_user_ids.extend([alice_id, bob_id])
            conv_id = await _open_dialog_via_http(node_a["host"], alice_cookie, bob_login)

            alice_headers = {"Origin": f"http://{node_a['host']}", "Cookie": f"{COOKIE_NAME}={alice_cookie}"}
            bob_headers = {"Origin": f"http://{node_b['host']}", "Cookie": f"{COOKIE_NAME}={bob_cookie}"}

            async with (
                _ws_connect(f"ws://{node_a['host']}/ws", alice_headers) as alice_ws,
                _ws_connect(f"ws://{node_b['host']}/ws", bob_headers) as bob_ws,
            ):
                await asyncio.gather(
                    _recv_until(alice_ws, lambda ev: ev.get("type") == "dialog_sync"),
                    _recv_until(bob_ws, lambda ev: ev.get("type") == "dialog_sync"),
                )

                # 1. Control message BEFORE heartbeat expiry: MUST reach Process B via /internal/deliver
                ctrl_id = str(uuid4())
                await alice_ws.send(json.dumps({
                    "type": "send_message",
                    "client_msg_id": ctrl_id,
                    "conversation_id": conv_id,
                    "kind": "text",
                    "payload": {"text": f"Контрольное до просрочки ({suffix})"},
                }))
                ctrl_ack, ctrl_bob = await asyncio.gather(
                    _recv_until(alice_ws, lambda ev: ev.get("type") == "ack" and ev.get("client_msg_id") == ctrl_id),
                    _recv_until(bob_ws, lambda ev: ev.get("type") == "message" and ev.get("seq") == 1),
                )
                assert ctrl_ack["seq"] == 1 and ctrl_bob["seq"] == 1
                state_b_ctrl = await _control_get(node_b["host"])
                assert any(
                    d["conversation_id"] == conv_id and d["seq"] == 1
                    for d in state_b_ctrl["deliveries"]
                ), f"Control message must be delivered to Node B via /internal/deliver, got {state_b_ctrl['deliveries']}"

                # 2. Suppress Process B heartbeats and expire ONLY Process B's heartbeat in PostgreSQL,
                #    keeping Bob's session fresh in `sessions`.
                await _control_post(node_b["host"], "/__test_control/suppress_heartbeat", {"suppress": True})
                await conn.execute(
                    "UPDATE node_registry SET last_heartbeat = now() - interval '60 seconds' WHERE node_id = $1;",
                    node_b["node_id"],
                )
                await conn.execute(
                    "UPDATE sessions SET last_seen = now() WHERE user_id = $1 AND node_id = $2;",
                    bob_id,
                    node_b["node_id"],
                )

                # 3. Send message #2 on Process A while Process B heartbeat is expired and Bob's session is fresh
                msg2_id = str(uuid4())
                await alice_ws.send(json.dumps({
                    "type": "send_message",
                    "client_msg_id": msg2_id,
                    "conversation_id": conv_id,
                    "kind": "text",
                    "payload": {"text": f"После просрочки heartbeat B ({suffix})"},
                }))
                ack2 = await _recv_until(
                    alice_ws,
                    lambda ev: ev.get("type") == "ack" and ev.get("client_msg_id") == msg2_id,
                )
                assert ack2["seq"] == 2

                # Wait briefly for any stray background _send_remote_deliver task
                await asyncio.sleep(0.4)

                state_b_after = await _control_get(node_b["host"])
                seq2_delivers = [
                    d for d in state_b_after["deliveries"]
                    if d["conversation_id"] == conv_id and d["seq"] == 2
                ]
                assert seq2_delivers == [], (
                    f"Node B with expired heartbeat must receive ZERO /internal/deliver requests for seq=2, got {seq2_delivers}"
                )

                # Confirm Bob's session row in PostgreSQL is STILL fresh while Node B's heartbeat is expired
                fresh_session = await conn.fetchval(
                    """
                    SELECT true FROM sessions
                    WHERE user_id = $1 AND node_id = $2
                      AND last_seen >= now() - interval '15 seconds';
                    """,
                    bob_id,
                    node_b["node_id"],
                )
                expired_node = await conn.fetchval(
                    """
                    SELECT true FROM node_registry
                    WHERE node_id = $1
                      AND last_heartbeat < now() - interval '15 seconds';
                    """,
                    node_b["node_id"],
                )
                assert fresh_session is True, "Bob's session in PostgreSQL must still be fresh"
                assert expired_node is True, "Node B heartbeat in PostgreSQL must be expired"
        finally:
            if created_user_ids:
                await conn.execute("DELETE FROM users WHERE id = ANY($1::int[]);", created_user_ids)
