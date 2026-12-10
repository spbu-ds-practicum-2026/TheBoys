"""
Standalone runner for an independent TheBoys application node OS process in multi-node tests.

Launched as a separate subprocess per node (Node A, Node B) with its own OS PID, Python
interpreter, asyncpg connection pool, NODE_ID, NODE_ENDPOINT_URL, and FastAPI lifespan.
Wraps the unmodified `services.app.main:app` with a minimal test-only ASGI control layer
(`/__test_control/*`) for deterministic fault injection and delivery spying without modifying
production application code.
"""

import json
import os

import uvicorn

# Import the real unmodified application node (reads NODE_ID, DATABASE_URL, secrets from env)
from services.app.main import app as real_app
from services.app.db import db as process_db


class TestNodeControlASGI:
    """Test-only ASGI wrapper exposing /__test_control/* and fault-injection hooks."""

    def __init__(self, app):
        self.app = app
        self.server: uvicorn.Server | None = None
        self.drop_next_ack = False
        self.dropped_ack: dict | None = None
        self.fail_seq: int | None = None
        self.fail_conversation_id: int | None = None
        self.failed_deliveries: list[dict] = []
        self.deliveries: list[dict] = []
        self._orig_heartbeat = process_db.heartbeat_node
        self._heartbeat_suppressed = False

    async def _send_json(self, send, status_code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({
            "type": "http.response.body",
            "body": body,
            "more_body": False,
        })

    async def _read_http_body(self, receive) -> tuple[list[dict], bytes]:
        chunks: list[dict] = []
        parts: list[bytes] = []
        while True:
            msg = await receive()
            chunks.append(msg)
            if msg["type"] == "http.request":
                parts.append(msg.get("body", b""))
                if not msg.get("more_body", False):
                    break
            else:
                break
        return chunks, b"".join(parts)

    async def _handle_control(self, scope, receive, send) -> None:
        path = scope.get("path", "")
        method = scope.get("method", "GET")

        if method == "GET" and path == "/__test_control/state":
            await self._send_json(send, 200, {
                "pid": os.getpid(),
                "node_id": getattr(self.app.state, "node_id", None),
                "dropped_ack": self.dropped_ack,
                "failed_deliveries": self.failed_deliveries,
                "deliveries": self.deliveries,
                "heartbeat_suppressed": self._heartbeat_suppressed,
            })
            return

        if method == "POST" and path == "/__test_control/drop_next_ack":
            await self._read_http_body(receive)
            self.drop_next_ack = True
            self.dropped_ack = None
            await self._send_json(send, 200, {"ok": True})
            return

        if method == "POST" and path == "/__test_control/fail_deliver":
            _, raw = await self._read_http_body(receive)
            data = json.loads(raw.decode("utf-8")) if raw else {}
            self.fail_seq = data.get("seq")
            self.fail_conversation_id = data.get("conversation_id")
            await self._send_json(send, 200, {"ok": True})
            return

        if method == "POST" and path == "/__test_control/suppress_heartbeat":
            _, raw = await self._read_http_body(receive)
            data = json.loads(raw.decode("utf-8")) if raw else {}
            suppress = bool(data.get("suppress", True))
            self._heartbeat_suppressed = suppress
            if suppress:
                async def _noop_heartbeat(_node_id: str):
                    return
                process_db.heartbeat_node = _noop_heartbeat
            else:
                process_db.heartbeat_node = self._orig_heartbeat
            await self._send_json(send, 200, {"ok": True, "heartbeat_suppressed": suppress})
            return

        if method == "POST" and path == "/__test_control/shutdown":
            await self._read_http_body(receive)
            if self.server is not None:
                self.server.should_exit = True
            await self._send_json(send, 200, {"ok": True})
            return

        await self._send_json(send, 404, {"error": f"Unknown control endpoint: {method} {path}"})

    async def __call__(self, scope, receive, send):
        scope_type = scope["type"]

        if scope_type == "lifespan":
            await self.app(scope, receive, send)
            return

        if scope_type == "http":
            path = scope.get("path", "")
            if path.startswith("/__test_control/"):
                await self._handle_control(scope, receive, send)
                return

            if scope.get("method") == "POST" and path == "/internal/deliver":
                chunks, raw_body = await self._read_http_body(receive)
                try:
                    parsed = json.loads(raw_body.decode("utf-8"))
                except Exception:
                    parsed = {}

                event = parsed.get("event") or {}
                seq = event.get("seq")
                conv_id = event.get("conversation_id")

                if self.fail_seq is not None and seq == self.fail_seq and (
                    self.fail_conversation_id is None or conv_id == self.fail_conversation_id
                ):
                    self.failed_deliveries.append({
                        "conversation_id": conv_id,
                        "seq": seq,
                        "status": 503,
                    })
                    await self._send_json(send, 503, {
                        "code": "INJECTED_DELIVERY_FAILURE",
                        "message": f"Injected inter-node delivery failure for seq={seq}",
                    })
                    return

                self.deliveries.append({
                    "conversation_id": conv_id,
                    "seq": seq,
                    "event_type": event.get("type"),
                    "targets": parsed.get("targets") or [],
                })

                chunk_iter = iter(chunks)

                async def replay_receive():
                    try:
                        return next(chunk_iter)
                    except StopIteration:
                        return await receive()

                await self.app(scope, replay_receive, send)
                return

            await self.app(scope, receive, send)
            return

        if scope_type == "websocket":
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
                        return
                await send(message)

            await self.app(scope, wrapped_receive, wrapped_send)
            return

        await self.app(scope, receive, send)


def main() -> None:
    port = int(os.environ["NODE_PORT"])
    wrapped = TestNodeControlASGI(real_app)
    config = uvicorn.Config(wrapped, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    server = uvicorn.Server(config)
    wrapped.server = server
    server.run()


if __name__ == "__main__":
    main()
