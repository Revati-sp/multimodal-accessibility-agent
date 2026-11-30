/**
 * Gateway transport using only the documented endpoints in docs/api-contracts.md, plus the
 * /ws/session protocol implemented on feat/yukta-platform (services/gateway/ws.py).
 * This transport never fabricates success.
 */
import { JsonClient, type TokenProvider } from '../api/client';
import {
  parseJournalResponse,
  parseReadiness,
  parseSummaryResponse,
  parseTaskView,
  type ApprovalRequest,
  type InterruptRequest,
  type TaskCreate,
} from '../api/contracts';
import type { EventStream, EventStreamHandlers, StreamStopReason, Transport } from './types';

export interface HttpTransportOptions {
  baseUrl: string;
  enableWebSocket: boolean;
  timeoutMs?: number;
  fetchImpl?: typeof fetch;
  webSocketImpl?: typeof WebSocket;
  /** Same token for HTTP and WebSocket: the gateway scopes tasks to the token's user. */
  getToken?: TokenProvider;
}

const enc = encodeURIComponent;

export function createHttpTransport(options: HttpTransportOptions): Transport {
  const clientOptions: ConstructorParameters<typeof JsonClient>[0] = { baseUrl: options.baseUrl };
  if (options.timeoutMs !== undefined) clientOptions.timeoutMs = options.timeoutMs;
  if (options.fetchImpl !== undefined) clientOptions.fetchImpl = options.fetchImpl;
  if (options.getToken !== undefined) clientOptions.getToken = options.getToken;
  const client = new JsonClient(clientOptions);
  const getToken = options.getToken ?? (async () => null);

  return {
    mode: 'http',
    streamLabel: options.enableWebSocket
      ? 'Gateway WebSocket /ws/session (falls back to polling if unavailable)'
      : 'Polling the gateway (WebSocket disabled in this build)',
    async createTask(request: TaskCreate) {
      return parseTaskView(await client.post('/api/v1/tasks', request));
    },
    async getTask(taskId) {
      return parseTaskView(await client.get(`/api/v1/tasks/${enc(taskId)}`));
    },
    async getJournal(taskId) {
      return parseJournalResponse(await client.get(`/api/v1/tasks/${enc(taskId)}/journal`));
    },
    async getSummary(taskId) {
      return parseSummaryResponse(await client.get(`/api/v1/tasks/${enc(taskId)}/summary`));
    },
    async interrupt(taskId, request: InterruptRequest) {
      return parseTaskView(await client.post(`/api/v1/tasks/${enc(taskId)}/interrupt`, request));
    },
    async submitApproval(taskId, stepId, request: ApprovalRequest) {
      // The response is "reserved" in the frozen contract. The page re-reads the task afterwards
      // and never treats this response as proof that the action ran.
      return client.post(`/api/v1/tasks/${enc(taskId)}/confirmations/${enc(stepId)}`, request);
    },
    async getReadiness() {
      // 503 means "degraded" and still carries a readiness body.
      return parseReadiness(await client.get('/health/ready', { acceptStatuses: [503] }));
    },
    openEventStream(taskId, handlers) {
      if (!options.enableWebSocket) return null;
      return openTaskSocket(webSocketUrl(options.baseUrl), taskId, getToken, handlers, options.webSocketImpl ?? WebSocket);
    },
  };
}

export function webSocketUrl(baseUrl: string): string {
  const base = baseUrl || window.location.origin;
  return `${base.replace(/\/+$/, '').replace(/^http/, 'ws')}/ws/session`;
}

/** Gateway close codes that mean "do not reconnect". */
export const TERMINAL_CLOSE_CODES: Record<number, StreamStopReason> = {
  4400: 'bad-message',
  4401: 'auth',
  4404: 'not-found',
  4429: 'too-many',
  4503: 'unavailable',
};

export const MAX_RECONNECT_ATTEMPTS = 6;

/**
 * One task's event stream over /ws/session, with capped exponential reconnect.
 *
 * Protocol (services/gateway/ws.py): after open, send
 *   {"type":"auth","token":<token|null>} then {"type":"subscribe","task_id","after_event_id"?}.
 * The server sends only TaskEvent frames (no acks) and replays history on subscribe. On reconnect
 * we pass the last event_id we saw, and the consumer still deduplicates by event_id.
 */
export function openTaskSocket(
  url: string,
  taskId: string,
  getToken: TokenProvider,
  handlers: EventStreamHandlers,
  WebSocketImpl: typeof WebSocket,
): EventStream {
  let socket: WebSocket | null = null;
  let closed = false;
  let attempt = 0;
  let lastEventId: string | undefined;
  let retryTimer: ReturnType<typeof setTimeout> | undefined;

  const stop = (reason: StreamStopReason) => {
    closed = true;
    handlers.onStatus('disconnected');
    handlers.onStopped?.(reason);
  };

  const connect = () => {
    handlers.onStatus(attempt === 0 ? 'connecting' : 'reconnecting');
    const ws = new WebSocketImpl(url);
    socket = ws;
    ws.onopen = () => {
      void (async () => {
        let token: string | null = null;
        try {
          token = await getToken();
        } catch {
          ws.close();
          stop('auth');
          return;
        }
        if (closed || ws.readyState !== 1) return;
        ws.send(JSON.stringify({ type: 'auth', token }));
        const subscribe: Record<string, string> = { type: 'subscribe', task_id: taskId };
        if (lastEventId) subscribe.after_event_id = lastEventId;
        ws.send(JSON.stringify(subscribe));
        attempt = 0;
        handlers.onStatus('connected');
      })();
    };
    ws.onmessage = (message: MessageEvent) => {
      let data: unknown;
      try {
        data = JSON.parse(String(message.data));
      } catch {
        handlers.onMessage({ malformed: true });
        return;
      }
      if (typeof data === 'object' && data !== null) {
        const d = data as { task_id?: unknown; event_id?: unknown };
        if (d.task_id === taskId && typeof d.event_id === 'string') lastEventId = d.event_id;
      }
      handlers.onMessage(data);
    };
    ws.onclose = (event: CloseEvent) => {
      if (closed) return;
      const terminal = TERMINAL_CLOSE_CODES[event.code];
      if (terminal) {
        stop(terminal);
        return;
      }
      attempt += 1;
      if (attempt > MAX_RECONNECT_ATTEMPTS) {
        stop('gave-up');
        return;
      }
      handlers.onStatus('reconnecting');
      retryTimer = setTimeout(connect, Math.min(30_000, 500 * 2 ** attempt));
    };
  };
  connect();

  return {
    close() {
      if (closed) return;
      closed = true;
      clearTimeout(retryTimer);
      socket?.close();
      handlers.onStatus('disconnected');
    },
  };
}
