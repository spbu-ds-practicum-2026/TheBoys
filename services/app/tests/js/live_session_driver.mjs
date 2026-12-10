// Node.js 22 harness that runs the unmodified stock client (Session + Store + Connection)
// against real HTTP/WebSocket application nodes for cross-node recovery integration tests.
import readline from 'node:readline';

const userId = Number(process.env.DRIVER_USER_ID);
const initialHost = process.env.DRIVER_HOST;
const sessionCookie = process.env.DRIVER_COOKIE;

if (!Number.isInteger(userId) || !initialHost || !sessionCookie) {
  console.error('Missing DRIVER_USER_ID, DRIVER_HOST, or DRIVER_COOKIE');
  process.exit(2);
}

const NativeFetch = globalThis.fetch;
const NativeWebSocket = globalThis.WebSocket;

if (typeof NativeWebSocket !== 'function') {
  console.error('Global WebSocket is not available (requires Node.js >= 22)');
  process.exit(2);
}

const wireLog = [];
const socketHistory = [];
let nextHostOnClose = null;

globalThis.location = {
  protocol: 'http:',
  host: initialHost,
  href: `http://${initialHost}/chats`,
};

globalThis.fetch = async (url, options = {}) => {
  const fullUrl = typeof url === 'string' && url.startsWith('/')
    ? `http://${globalThis.location.host}${url}`
    : url;
  const headers = new Headers(options.headers || {});
  headers.set('Cookie', `session=${sessionCookie}`);
  headers.set('Origin', `http://${globalThis.location.host}`);
  return NativeFetch(fullUrl, { ...options, headers });
};

class TestWebSocket {
  static CONNECTING = NativeWebSocket.CONNECTING;
  static OPEN = NativeWebSocket.OPEN;
  static CLOSING = NativeWebSocket.CLOSING;
  static CLOSED = NativeWebSocket.CLOSED;

  constructor(url) {
    const parsed = new URL(url);
    const origin = `${parsed.protocol === 'wss:' ? 'https:' : 'http:'}//${parsed.host}`;
    this._host = parsed.host;
    this._inner = new NativeWebSocket(url, {
      headers: {
        Cookie: `session=${sessionCookie}`,
        Origin: origin,
      },
    });
    socketHistory.push({ event: 'connect', url, host: parsed.host });

    this._inner.onopen = (ev) => {
      socketHistory.push({ event: 'open', url, host: parsed.host });
      this.onopen?.(ev);
    };
    this._inner.onmessage = (ev) => {
      let data = null;
      try { data = JSON.parse(ev.data); } catch { /* ignore non-JSON */ }
      wireLog.push({ dir: 'in', host: parsed.host, data });
      this.onmessage?.(ev);
    };
    this._inner.onclose = (ev) => {
      socketHistory.push({ event: 'close', url, host: parsed.host, code: ev.code });
      if (nextHostOnClose) {
        globalThis.location.host = nextHostOnClose;
        globalThis.location.href = `http://${nextHostOnClose}/chats`;
        nextHostOnClose = null;
      }
      this.onclose?.(ev);
    };
    this._inner.onerror = () => {
      // Errors are followed by onclose, which drives reconnect in ws.js.
    };
  }

  get readyState() {
    return this._inner.readyState;
  }

  send(raw) {
    let data = null;
    try { data = JSON.parse(raw); } catch { /* ignore non-JSON */ }
    wireLog.push({ dir: 'out', host: this._host, data });
    return this._inner.send(raw);
  }

  close(code, reason) {
    return code !== undefined ? this._inner.close(code, reason) : this._inner.close();
  }
}

globalThis.WebSocket = TestWebSocket;

const { Session } = await import('../../static/js/session.js');
const session = new Session(userId);

function buildSnapshot(conversationId) {
  let convData = null;
  if (conversationId !== undefined && conversationId !== null) {
    const conv = session.store.get(conversationId);
    if (conv) {
      convData = {
        id: conv.id,
        loaded: conv.loaded,
        knownSeq: conv.knownSeq,
        unread: conv.unread,
        windowStart: session.store.windowStart(conv),
        windowEnd: session.store.windowEnd(conv),
        messages: conv.messages.map((m) => ({
          seq: m.seq,
          senderId: m.senderId,
          clientMsgId: m.clientMsgId,
          kind: m.kind,
          payload: m.payload,
        })),
        pending: conv.pending.map((p) => ({
          clientMsgId: p.clientMsgId,
          status: p.status,
          seq: p.seq,
          payload: p.payload,
        })),
        timeline: session.store.timeline(conv).map((item) => ({
          seq: item.seq,
          senderId: item.senderId,
          clientMsgId: item.clientMsgId,
          state: item.state,
          payload: item.payload,
        })),
      };
    }
  }
  return {
    host: globalThis.location.host,
    state: session.state,
    currentId: session.currentId,
    conv: convData,
    wireLog: [...wireLog],
    socketHistory: [...socketHistory],
  };
}

function shutdownSession() {
  const conn = session.connection;
  if (conn) {
    clearInterval(conn.pingTimer);
    clearTimeout(conn.pongTimer);
    clearTimeout(conn.retryTimer);
    if (conn.socket) {
      conn.socket.onopen = conn.socket.onmessage = conn.socket.onclose = null;
      try { conn.socket.close(); } catch { /* already closed */ }
    }
  }
  for (const entry of session.sendRetries.values()) {
    clearTimeout(entry.timer);
  }
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

for await (const line of rl) {
  const trimmed = line.trim();
  if (!trimmed) continue;
  let cmd;
  try {
    cmd = JSON.parse(trimmed);
  } catch (err) {
    process.stdout.write(`${JSON.stringify({ ok: false, error: String(err) })}\n`);
    continue;
  }

  try {
    switch (cmd.cmd) {
      case 'start':
        await session.start();
        process.stdout.write(`${JSON.stringify({ ok: true, id: cmd.id, snapshot: buildSnapshot(cmd.conversation_id) })}\n`);
        break;
      case 'open_conversation':
        session.openConversation(cmd.conversation_id);
        process.stdout.write(`${JSON.stringify({ ok: true, id: cmd.id, snapshot: buildSnapshot(cmd.conversation_id) })}\n`);
        break;
      case 'set_failover_host':
        nextHostOnClose = cmd.host;
        process.stdout.write(`${JSON.stringify({ ok: true, id: cmd.id })}\n`);
        break;
      case 'switch_host':
        globalThis.location.host = cmd.host;
        globalThis.location.href = `http://${cmd.host}/chats`;
        process.stdout.write(`${JSON.stringify({ ok: true, id: cmd.id })}\n`);
        break;
      case 'send_text':
        session.sendText(cmd.conversation_id, cmd.text);
        process.stdout.write(`${JSON.stringify({ ok: true, id: cmd.id, snapshot: buildSnapshot(cmd.conversation_id) })}\n`);
        break;
      case 'ping':
        session.connection.ping();
        process.stdout.write(`${JSON.stringify({ ok: true, id: cmd.id, snapshot: buildSnapshot(cmd.conversation_id) })}\n`);
        break;
      case 'snapshot':
        process.stdout.write(`${JSON.stringify({ ok: true, id: cmd.id, snapshot: buildSnapshot(cmd.conversation_id) })}\n`);
        break;
      case 'quit':
        shutdownSession();
        process.stdout.write(`${JSON.stringify({ ok: true, id: cmd.id })}\n`);
        process.exit(0);
        break;
      default:
        process.stdout.write(`${JSON.stringify({ ok: false, id: cmd.id, error: `Unknown cmd: ${cmd.cmd}` })}\n`);
        break;
    }
  } catch (err) {
    process.stdout.write(`${JSON.stringify({ ok: false, id: cmd.id, error: String(err?.stack || err) })}\n`);
  }
}

shutdownSession();
process.exit(0);
