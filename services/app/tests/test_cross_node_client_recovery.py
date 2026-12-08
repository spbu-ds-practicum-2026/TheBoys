"""
Cross-Node Stock Client Recovery Tests on Two Live App Nodes Sharing Real PostgreSQL.

Verifies the real unmodified stock JS client (services/app/static/js/session.js + store.js + ws.js)
connected over real WebSockets to two independent FastAPI app instances (Node A and Node B)
sharing a real PostgreSQL database:

1. Automatic client retry after lost ACK across nodes:
   - Stock client sends a message through Node A.
   - Message is committed in PostgreSQL, but the ACK frame is blocked and the WS drops before
     reaching the client.
   - Stock client automatically reconnects to Node B and itself retries send_message with the
     exact same client_msg_id, receives the original seq=1, and leaves exactly 1 row in PostgreSQL.
   - The next new message receives seq=2 without any gap.

2. Catch-up of a lost last message via ping without disconnecting or sending a newer message:
   - Alice is connected to Node A; Bob's stock client is connected to Node B with dialog 1..4 open.
   - Alice sends message #5 and receives ACK on Node A.
   - An error is injected and recorded ONLY on the inter-node POST /internal/deliver of #5 from A -> B.
   - Bob's WebSocket remains open and nobody sends message #6.
   - On the next ping, Bob's stock client learns last_seq=5, automatically requests history after #4
     (sync since_seq=4), and renders #5 exactly once.
   - Another reconciliation ping produces zero duplicates.
"""

import asyncio
from contextlib import asynccontextmanager
import inspect
import json
import os
from pathlib import Path
import socket
import subprocess
import time
from uuid import UUID, uuid4

import httpx
import pytest
import uvicorn
import websockets

# Ensure proxy settings and required secrets are present before importing services.app.main
os.environ["NO_PROXY"] = "localhost,127.0.0.1,::1"
os.environ["no_proxy"] = "localhost,127.0.0.1,::1"
os.environ.setdefault("INTERNAL_SECRET", "test-internal-secret-for-ci")
os.environ.setdefault("SESSION_SECRET", "test-session-secret-for-ci")

from services.app.auth import hash_password
from services.app.db import clean_postgres_dsn, db
from services.app.main import create_app, sign_session_cookie

DRIVER_PATH = Path(__file__).resolve().parent / "js" / "live_session_driver.mjs"


def _get_live_pg_dsn() -> str | None:
    raw = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    return clean_postgres_dsn(raw) if raw else None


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


class DropAckAfterCommitASGI:
    """
    Test-only ASGI wrapper around Node A that blocks the outgoing WS ACK frame right after
    Node A has committed the message to PostgreSQL, closing the socket before the client sees ACK.
    """

    def __init__(self, app):
        self.app = app
        self.drop_next_ack = False
        self.dropped_ack: dict | None = None
        self.ack_dropped_event = asyncio.Event()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "websocket":
            await self.app(scope, receive, send)
            return

        closed_by_fault = False

        async def wrapped_receive():
            if closed_by_fault:
                return {"type": "websocket.disconnect", "code": 1011}
            return await receive()

        async def wrapped_send(message):
            nonlocal closed_by_fault
            if closed_by_fault:
                return
            if self.drop_next_ack and message.get("type") == "websocket.send" and "text" in message:
                try:
                    data = json.loads(message["text"])
                except Exception:
                    data = None
                if isinstance(data, dict) and data.get("type") == "ack":
                    self.drop_next_ack = False
                    self.dropped_ack = data
                    closed_by_fault = True
                    await send({"type": "websocket.close", "code": 1011})
                    self.ack_dropped_event.set()
                    return
            await send(message)

        await self.app(scope, wrapped_receive, wrapped_send)


class FailDeliverForSeqASGI:
    """
    Test-only ASGI wrapper around Node B that injects and records an HTTP 503 failure ONLY
    on inter-node POST /internal/deliver requests carrying a specific message seq.
    """

    def __init__(self, app):
        self.app = app
        self.fail_seq: int | None = None
        self.fail_conversation_id: int | None = None
        self.failed_deliveries: list[dict] = []
        self.failure_event = asyncio.Event()

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] == "http"
            and scope.get("method") == "POST"
            and scope.get("path") == "/internal/deliver"
            and self.fail_seq is not None
        ):
            chunks: list[dict] = []
            body_parts: list[bytes] = []
            while True:
                msg = await receive()
                chunks.append(msg)
                if msg["type"] == "http.request":
                    body_parts.append(msg.get("body", b""))
                    if not msg.get("more_body", False):
                        break
                else:
                    break

            raw_body = b"".join(body_parts)
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
            except Exception:
                parsed = {}

            event = parsed.get("event") or {}
            seq = event.get("seq")
            conv_id = event.get("conversation_id")
            if seq == self.fail_seq and (
                self.fail_conversation_id is None or conv_id == self.fail_conversation_id
            ):
                self.failed_deliveries.append({
                    "conversation_id": conv_id,
                    "seq": seq,
                    "status": 503,
                })
                self.failure_event.set()
                payload = json.dumps({
                    "code": "INJECTED_DELIVERY_FAILURE",
                    "message": f"Injected inter-node delivery failure for seq={seq}",
                }).encode("utf-8")
                await send({
                    "type": "http.response.start",
                    "status": 503,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(payload)).encode("ascii")),
                    ],
                })
                await send({
                    "type": "http.response.body",
                    "body": payload,
                    "more_body": False,
                })
                return

            chunk_iter = iter(chunks)

            async def replay_receive():
                try:
                    return next(chunk_iter)
                except StopIteration:
                    return await receive()

            await self.app(scope, replay_receive, send)
            return

        await self.app(scope, receive, send)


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
async def _two_live_app_nodes(dsn: str, *, wrap_a=None, wrap_b=None):
    """
    Launch two independent FastAPI application nodes (Node A & Node B) on separate localhost ports,
    both connected to the same real PostgreSQL instance and registered in node_registry.
    """
    port_a = _free_port()
    port_b = _free_port()
    suffix = uuid4().hex[:8]
    node_a_id = f"node-a-{suffix}"
    node_b_id = f"node-b-{suffix}"
    host_a = f"127.0.0.1:{port_a}"
    host_b = f"127.0.0.1:{port_b}"

    prev_allowed_origins = os.environ.get("ALLOWED_ORIGINS")
    prev_in_memory = db.enable_in_memory
    prev_pool_connected = db.is_connected

    existing_origins = prev_allowed_origins or "http://localhost:8000,http://127.0.0.1:8000"
    os.environ["ALLOWED_ORIGINS"] = f"{existing_origins},http://{host_a},http://{host_b}"

    db.enable_in_memory = False
    if prev_pool_connected:
        await db.disconnect()
    await db.connect(dsn)
    assert db.is_connected and db.pool is not None, "Failed to connect to live PostgreSQL"

    app_a = create_app(node_id=node_a_id, endpoint_url=f"http://{host_a}")
    app_b = create_app(node_id=node_b_id, endpoint_url=f"http://{host_b}")
    asgi_a = wrap_a(app_a) if wrap_a else app_a
    asgi_b = wrap_b(app_b) if wrap_b else app_b

    server_a = uvicorn.Server(
        uvicorn.Config(asgi_a, host="127.0.0.1", port=port_a, log_level="error", lifespan="on")
    )
    server_b = uvicorn.Server(
        uvicorn.Config(asgi_b, host="127.0.0.1", port=port_b, log_level="error", lifespan="on")
    )
    server_a.install_signal_handlers = lambda: None
    server_b.install_signal_handlers = lambda: None

    task_a = asyncio.create_task(server_a.serve())
    task_b = asyncio.create_task(server_b.serve())

    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as hc:
            for host in (host_a, host_b):
                ready = False
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    try:
                        r = await hc.get(f"http://{host}/health")
                        if r.status_code == 200:
                            ready = True
                            break
                    except Exception:
                        pass
                    await asyncio.sleep(0.05)
                assert ready, f"Live app node at {host} did not become ready"

        yield (
            {"node_id": node_a_id, "host": host_a, "port": port_a, "asgi": asgi_a},
            {"node_id": node_b_id, "host": host_b, "port": port_b, "asgi": asgi_b},
        )
    finally:
        server_a.should_exit = True
        server_b.should_exit = True
        await asyncio.gather(task_a, task_b, return_exceptions=True)
        if db.is_connected and db.pool is not None:
            async with db.pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM node_registry WHERE node_id = ANY($1::text[]);",
                    [node_a_id, node_b_id],
                )
        await db.disconnect()
        db.enable_in_memory = prev_in_memory
        if prev_allowed_origins is None:
            os.environ.pop("ALLOWED_ORIGINS", None)
        else:
            os.environ["ALLOWED_ORIGINS"] = prev_allowed_origins


@pytest.mark.asyncio
async def test_live_postgres_stock_client_auto_retry_after_lost_ack_across_nodes():
    """
    Two app nodes (A, B) + shared PostgreSQL + unmodified stock JS client:
    1. Client sends a message via Node A; DB commits seq=1, but ACK is dropped and WS closes.
    2. Client automatically reconnects to Node B and ITSELF resends with the same client_msg_id.
    3. Node B returns original seq=1; DB keeps exactly 1 row.
    4. Next new message sent via client gets seq=2 with no gap.
    """
    dsn = _get_live_pg_dsn()
    if not dsn:
        pytest.skip("PostgreSQL not configured (set TEST_DATABASE_URL or DATABASE_URL)")
    _require_node_22()

    suffix = uuid4().hex[:8]
    created_user_ids: list[int] = []
    driver: StockClientDriver | None = None

    async with _two_live_app_nodes(dsn, wrap_a=DropAckAfterCommitASGI) as (node_a, node_b):
        drop_wrapper: DropAckAfterCommitASGI = node_a["asgi"]
        try:
            alice = await db.create_user(f"retry_alice_{suffix}", hash_password("Pass123!"))
            bob = await db.create_user(f"retry_bob_{suffix}", hash_password("Pass123!"))
            created_user_ids.extend([alice["id"], bob["id"]])
            conv = await db.find_or_create_conversation(alice["id"], bob["id"])
            conv_id = conv["id"]

            alice_cookie = sign_session_cookie(alice["id"])
            driver = StockClientDriver(alice["id"], node_a["host"], alice_cookie)
            await driver.start_process()

            await driver.call("start", conversation_id=conv_id)
            await driver.wait_for(
                conv_id,
                lambda s: s["state"] == "open"
                and any(e["dir"] == "in" and e["data"] and e["data"].get("type") == "dialog_sync" for e in s["wireLog"]),
            )
            await driver.call("open_conversation", conversation_id=conv_id)
            await driver.wait_for(conv_id, lambda s: s["conv"] is not None and s["conv"]["loaded"])

            # Arm ACK drop on Node A and route the client's next automatic reconnect to Node B
            drop_wrapper.drop_next_ack = True
            await driver.call("set_failover_host", host=node_b["host"])

            msg1_text = f"Первое сообщение с потерянным ACK ({suffix})"
            send_resp = await driver.call("send_text", conversation_id=conv_id, text=msg1_text)
            pending_items = send_resp["snapshot"]["conv"]["pending"]
            assert len(pending_items) == 1
            first_client_msg_id = pending_items[0]["clientMsgId"]

            # Wait until Node A committed the message to PostgreSQL and dropped the ACK frame
            await asyncio.wait_for(drop_wrapper.ack_dropped_event.wait(), timeout=10.0)
            assert drop_wrapper.dropped_ack is not None
            assert drop_wrapper.dropped_ack["client_msg_id"] == first_client_msg_id
            assert drop_wrapper.dropped_ack["seq"] == 1

            async with db.pool.acquire() as conn:
                rows_after_drop = await conn.fetch(
                    "SELECT seq, client_msg_id FROM messages WHERE conversation_id = $1 ORDER BY seq ASC;",
                    conv_id,
                )
            assert len(rows_after_drop) == 1
            assert rows_after_drop[0]["seq"] == 1
            assert str(rows_after_drop[0]["client_msg_id"]) == first_client_msg_id

            # Do NOT call send_text again — wait for the stock client ITSELF to reconnect to Node B,
            # automatically retransmit with the exact same client_msg_id, and receive ACK seq=1.
            snap_after_retry = await driver.wait_for(
                conv_id,
                lambda s: s["host"] == node_b["host"]
                and s["state"] == "open"
                and any(
                    e["dir"] == "in"
                    and e["host"] == node_b["host"]
                    and e["data"]
                    and e["data"].get("type") == "ack"
                    and e["data"].get("client_msg_id") == first_client_msg_id
                    for e in s["wireLog"]
                )
                and len(s["conv"]["pending"]) == 0,
                timeout=15.0,
            )

            wire = snap_after_retry["wireLog"]
            acks_from_a = [
                e for e in wire
                if e["dir"] == "in" and e["host"] == node_a["host"]
                and e["data"] and e["data"].get("type") == "ack"
            ]
            assert acks_from_a == [], f"Client must not receive ACK from Node A, got {acks_from_a}"

            retries_to_b = [
                e for e in wire
                if e["dir"] == "out" and e["host"] == node_b["host"]
                and e["data"] and e["data"].get("type") == "send_message"
                and e["data"].get("client_msg_id") == first_client_msg_id
            ]
            assert len(retries_to_b) >= 1, (
                f"Stock client did not automatically retry send_message with client_msg_id={first_client_msg_id} "
                f"on Node B; wireLog={wire}"
            )

            acks_from_b = [
                e["data"] for e in wire
                if e["dir"] == "in" and e["host"] == node_b["host"]
                and e["data"] and e["data"].get("type") == "ack"
                and e["data"].get("client_msg_id") == first_client_msg_id
            ]
            assert len(acks_from_b) >= 1 and all(a["seq"] == 1 for a in acks_from_b), (
                f"Expected ACK seq=1 from Node B for retried message, got {acks_from_b}"
            )

            # Verify PostgreSQL still has exactly 1 row (no duplicate) and last_seq == 1
            async with db.pool.acquire() as conn:
                rows_after_retry = await conn.fetch(
                    "SELECT seq, client_msg_id, payload->>'text' AS text FROM messages WHERE conversation_id = $1 ORDER BY seq ASC;",
                    conv_id,
                )
                last_seq_after_retry = await conn.fetchval(
                    "SELECT last_seq FROM conversations WHERE id = $1;",
                    conv_id,
                )
            assert len(rows_after_retry) == 1
            assert rows_after_retry[0]["seq"] == 1
            assert str(rows_after_retry[0]["client_msg_id"]) == first_client_msg_id
            assert rows_after_retry[0]["text"] == msg1_text
            assert last_seq_after_retry == 1

            # Next new message MUST get seq=2 without any gap
            msg2_text = f"Второе сообщение без пропуска ({suffix})"
            await driver.call("send_text", conversation_id=conv_id, text=msg2_text)
            snap_after_second = await driver.wait_for(
                conv_id,
                lambda s: len(s["conv"]["messages"]) == 2 and len(s["conv"]["pending"]) == 0,
                timeout=10.0,
            )

            assert [(m["seq"], m["payload"]["text"]) for m in snap_after_second["conv"]["messages"]] == [
                (1, msg1_text),
                (2, msg2_text),
            ]
            async with db.pool.acquire() as conn:
                final_rows = await conn.fetch(
                    "SELECT seq, payload->>'text' AS text FROM messages WHERE conversation_id = $1 ORDER BY seq ASC;",
                    conv_id,
                )
                final_last_seq = await conn.fetchval(
                    "SELECT last_seq FROM conversations WHERE id = $1;",
                    conv_id,
                )
            assert [(r["seq"], r["text"]) for r in final_rows] == [(1, msg1_text), (2, msg2_text)]
            assert final_last_seq == 2
        finally:
            if driver is not None:
                await driver.close()
            if created_user_ids and db.pool is not None:
                async with db.pool.acquire() as conn:
                    await conn.execute("DELETE FROM users WHERE id = ANY($1::int[]);", created_user_ids)


@pytest.mark.asyncio
async def test_live_postgres_stock_client_catches_up_lost_last_message_via_ping():
    """
    Two app nodes (A, B) + shared PostgreSQL + unmodified stock JS client:
    1. Alice connects to Node A; Bob's stock JS client connects to Node B with dialog open (msgs 1..4).
    2. Alice sends msg #5 and receives ACK on Node A.
    3. Inter-node delivery A -> B fails ONLY for msg #5 (error injected and recorded on Node B).
    4. Bob's WebSocket remains open and no msg #6 is sent.
    5. On the next ping, Bob's stock client observes last_seq=5, automatically sends sync(since_seq=4),
       and displays msg #5 exactly once.
    6. A follow-up ping reconciliation produces zero duplicates.
    """
    dsn = _get_live_pg_dsn()
    if not dsn:
        pytest.skip("PostgreSQL not configured (set TEST_DATABASE_URL or DATABASE_URL)")
    _require_node_22()

    suffix = uuid4().hex[:8]
    created_user_ids: list[int] = []
    bob_driver: StockClientDriver | None = None

    async with _two_live_app_nodes(dsn, wrap_b=FailDeliverForSeqASGI) as (node_a, node_b):
        fail_deliver: FailDeliverForSeqASGI = node_b["asgi"]
        try:
            alice = await db.create_user(f"catchup_alice_{suffix}", hash_password("Pass123!"))
            bob = await db.create_user(f"catchup_bob_{suffix}", hash_password("Pass123!"))
            created_user_ids.extend([alice["id"], bob["id"]])
            conv = await db.find_or_create_conversation(alice["id"], bob["id"])
            conv_id = conv["id"]

            alice_cookie = sign_session_cookie(alice["id"])
            bob_cookie = sign_session_cookie(bob["id"])

            # Start Bob's stock JS client on Node B and open the conversation
            bob_driver = StockClientDriver(bob["id"], node_b["host"], bob_cookie)
            await bob_driver.start_process()
            await bob_driver.call("start", conversation_id=conv_id)
            await bob_driver.wait_for(
                conv_id,
                lambda s: s["state"] == "open"
                and any(e["dir"] == "in" and e["data"] and e["data"].get("type") == "dialog_sync" for e in s["wireLog"]),
            )
            await bob_driver.call("open_conversation", conversation_id=conv_id)
            await bob_driver.wait_for(conv_id, lambda s: s["conv"] is not None and s["conv"]["loaded"])

            # Connect Alice to Node A and send messages #1..#4
            alice_headers = {
                "Origin": f"http://{node_a['host']}",
                "Cookie": f"session={alice_cookie}",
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

                # Confirm Bob's stock client received #1..#4 live over its open WS on Node B
                snap_1_4 = await bob_driver.wait_for(
                    conv_id,
                    lambda s: s["conv"]["windowEnd"] == 4 and len(s["conv"]["messages"]) == 4,
                    timeout=10.0,
                )
                assert [m["seq"] for m in snap_1_4["conv"]["messages"]] == [1, 2, 3, 4]
                assert all(ev["event"] != "close" for ev in snap_1_4["socketHistory"])

                # Inject and record inter-node delivery failure ONLY for message #5 (A -> B)
                fail_deliver.fail_conversation_id = conv_id
                fail_deliver.fail_seq = 5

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

                # Confirm the exact A -> B delivery error for #5 was triggered and recorded
                await asyncio.wait_for(fail_deliver.failure_event.wait(), timeout=10.0)
                assert len(fail_deliver.failed_deliveries) == 1
                assert fail_deliver.failed_deliveries[0] == {
                    "conversation_id": conv_id,
                    "seq": 5,
                    "status": 503,
                }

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

                # Trigger the next ping on Bob's stock client (no message #6 is ever sent!)
                await bob_driver.call("ping", conversation_id=conv_id)
                snap_after_ping = await bob_driver.wait_for(
                    conv_id,
                    lambda s: s["conv"]["windowEnd"] == 5 and len(s["conv"]["messages"]) == 5,
                    timeout=10.0,
                )

                # Verify Bob's stock client itself learned last_seq=5 via dialog_sync and requested since_seq=4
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

                assert [(m["seq"], m["payload"]["text"]) for m in snap_after_ping["conv"]["timeline"]] == [
                    (i + 1, expected_texts[i]) for i in range(5)
                ]
                assert all(ev["event"] != "close" for ev in snap_after_ping["socketHistory"])

                # Trigger one more ping reconciliation and confirm zero duplicates and no #6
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

                assert [(m["seq"], m["payload"]["text"]) for m in snap_after_second_ping["conv"]["timeline"]] == [
                    (i + 1, expected_texts[i]) for i in range(5)
                ]
                assert all(ev["event"] != "close" for ev in snap_after_second_ping["socketHistory"])

                async with db.pool.acquire() as conn:
                    final_last_seq = await conn.fetchval(
                        "SELECT last_seq FROM conversations WHERE id = $1;",
                        conv_id,
                    )
                assert final_last_seq == 5, "No message #6 should have been sent"
        finally:
            if bob_driver is not None:
                await bob_driver.close()
            if created_user_ids and db.pool is not None:
                async with db.pool.acquire() as conn:
                    await conn.execute("DELETE FROM users WHERE id = ANY($1::int[]);", created_user_ids)
