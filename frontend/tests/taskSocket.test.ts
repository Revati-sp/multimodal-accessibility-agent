import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createDevTokenProvider } from '../src/config';
import { eventFixtures } from '../src/fixtures/mockEvents';
import { DEMO_TASK_ID, taskFixtures } from '../src/fixtures/mockTasks';
import { useTaskEvents } from '../src/hooks/useTaskEvents';
import { MAX_RECONNECT_ATTEMPTS, createHttpTransport, openTaskSocket } from '../src/transport/httpTransport';
import type { EventStreamHandlers } from '../src/transport/types';

/** Minimal stand-in for the browser WebSocket, driven by the test. */
class FakeSocket {
  static instances: FakeSocket[] = [];
  readyState = 0;
  sent: unknown[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  onclose: ((e: { code: number }) => void) | null = null;
  constructor(public url: string) {
    FakeSocket.instances.push(this);
  }
  send(data: string) {
    this.sent.push(JSON.parse(data));
  }
  close() {
    this.readyState = 3;
  }
  // test helpers
  open() {
    this.readyState = 1;
    this.onopen?.();
  }
  receive(frame: unknown) {
    this.onmessage?.({ data: JSON.stringify(frame) });
  }
  serverClose(code: number) {
    this.readyState = 3;
    this.onclose?.({ code });
  }
}

const WS = FakeSocket as unknown as typeof WebSocket;
const flush = () => act(async () => Promise.resolve());

function handlers(): EventStreamHandlers & { statuses: string[]; messages: unknown[]; stopped: string[] } {
  const statuses: string[] = [];
  const messages: unknown[] = [];
  const stopped: string[] = [];
  return {
    statuses,
    messages,
    stopped,
    onMessage: (m) => messages.push(m),
    onStatus: (s) => statuses.push(s),
    onStopped: (r) => stopped.push(r),
  };
}

beforeEach(() => {
  FakeSocket.instances = [];
});
afterEach(() => vi.useRealTimers());

describe('/ws/session client protocol (services/gateway/ws.py)', () => {
  it('sends auth then subscribe after open, then reports connected', async () => {
    const h = handlers();
    openTaskSocket('ws://gw/ws/session', 'task-1', async () => null, h, WS);
    const ws = FakeSocket.instances[0]!;
    expect(ws.url).toBe('ws://gw/ws/session');
    expect(h.statuses).toEqual(['connecting']);
    ws.open();
    await flush();
    expect(ws.sent).toEqual([
      { type: 'auth', token: null },
      { type: 'subscribe', task_id: 'task-1' },
    ]);
    expect(h.statuses.at(-1)).toBe('connected');
  });

  it('sends the same token used for HTTP', async () => {
    const h = handlers();
    openTaskSocket('ws://gw/ws/session', 'task-1', async () => 'v1.claims.sig', h, WS);
    FakeSocket.instances[0]!.open();
    await flush();
    expect(FakeSocket.instances[0]!.sent[0]).toEqual({ type: 'auth', token: 'v1.claims.sig' });
  });

  it('passes frames through and resubscribes with after_event_id after a dropped connection', async () => {
    vi.useFakeTimers();
    const h = handlers();
    openTaskSocket('ws://gw/ws/session', 'task-1', async () => null, h, WS);
    const first = FakeSocket.instances[0]!;
    first.open();
    await flush();
    first.receive({ ...eventFixtures.planning, task_id: 'task-1', event_id: 'e-1' });
    first.receive({ ...eventFixtures.planning, task_id: 'task-1', event_id: 'e-2' });
    expect(h.messages).toHaveLength(2);
    first.serverClose(1006); // abnormal: should reconnect
    expect(h.statuses.at(-1)).toBe('reconnecting');
    vi.advanceTimersByTime(1000);
    const second = FakeSocket.instances[1]!;
    second.open();
    await flush();
    expect(second.sent).toEqual([
      { type: 'auth', token: null },
      { type: 'subscribe', task_id: 'task-1', after_event_id: 'e-2' },
    ]);
  });

  it.each([
    [4401, 'auth'],
    [4404, 'not-found'],
    [4400, 'bad-message'],
    [4429, 'too-many'],
    [4503, 'unavailable'],
  ])('close code %i stops for good with reason %s (no reconnect)', async (code, reason) => {
    vi.useFakeTimers();
    const h = handlers();
    openTaskSocket('ws://gw/ws/session', 'task-1', async () => null, h, WS);
    FakeSocket.instances[0]!.open();
    await flush();
    FakeSocket.instances[0]!.serverClose(code);
    vi.advanceTimersByTime(60_000);
    expect(FakeSocket.instances).toHaveLength(1);
    expect(h.stopped).toEqual([reason]);
    expect(h.statuses.at(-1)).toBe('disconnected');
  });

  it('gives up after repeated failures instead of retrying forever', () => {
    vi.useFakeTimers();
    const h = handlers();
    openTaskSocket('ws://gw/ws/session', 'task-1', async () => null, h, WS);
    for (let i = 0; i <= MAX_RECONNECT_ATTEMPTS; i += 1) {
      FakeSocket.instances.at(-1)!.serverClose(1006);
      vi.advanceTimersByTime(60_000);
    }
    expect(h.stopped).toEqual(['gave-up']);
    expect(FakeSocket.instances).toHaveLength(MAX_RECONNECT_ATTEMPTS + 1);
  });

  it('close() from the client does not reconnect', () => {
    vi.useFakeTimers();
    const h = handlers();
    const stream = openTaskSocket('ws://gw/ws/session', 'task-1', async () => null, h, WS);
    stream.close();
    FakeSocket.instances[0]!.serverClose(1000);
    vi.advanceTimersByTime(60_000);
    expect(FakeSocket.instances).toHaveLength(1);
    expect(h.stopped).toEqual([]);
  });
});

describe('useTaskEvents with the gateway socket', () => {
  function gatewayTransport() {
    return createHttpTransport({ baseUrl: 'http://gw.test', enableWebSocket: true, webSocketImpl: WS, fetchImpl: vi.fn() as unknown as typeof fetch });
  }

  it('re-reads the task when the socket connects and deduplicates replayed events', async () => {
    const onPoll = vi.fn();
    const onEvent = vi.fn();
    const transport = gatewayTransport();
    const { result } = renderHook(() => useTaskEvents(transport, DEMO_TASK_ID, { onPoll, onEvent }));
    const ws = FakeSocket.instances[0]!;
    expect(ws.url).toBe('ws://gw.test/ws/session');
    ws.open();
    await flush();
    expect(result.current.status).toBe('connected');
    expect(onPoll).toHaveBeenCalledTimes(1);
    act(() => {
      ws.receive(eventFixtures.created);
      ws.receive(eventFixtures.planning);
      ws.receive(eventFixtures.created); // replay
    });
    expect(result.current.events).toHaveLength(2);
    expect(onEvent).toHaveBeenCalledTimes(2);
  });

  it('falls back to polling when the gateway closes with 4503 (no Redis)', async () => {
    vi.useFakeTimers();
    const onPoll = vi.fn();
    const transport = gatewayTransport();
    const { result } = renderHook(() => useTaskEvents(transport, DEMO_TASK_ID, { onPoll, pollIntervalMs: 1000 }));
    FakeSocket.instances[0]!.open();
    await flush();
    act(() => FakeSocket.instances[0]!.serverClose(4503));
    expect(result.current.status).toBe('polling');
    expect(result.current.stopReason).toBe('unavailable');
    const before = onPoll.mock.calls.length;
    act(() => vi.advanceTimersByTime(3100));
    expect(onPoll.mock.calls.length - before).toBe(3);
  });

  it('still uses polling when the WebSocket is disabled', () => {
    const transport = createHttpTransport({ baseUrl: '', enableWebSocket: false, fetchImpl: vi.fn() as unknown as typeof fetch });
    const { result } = renderHook(() => useTaskEvents(transport, taskFixtures.created.task_id));
    expect(result.current.status).toBe('polling');
    expect(FakeSocket.instances).toHaveLength(0);
  });
});

describe('dev token and HTTP auth', () => {
  it('fetches /dev/token once, reuses it, and sends it as a bearer header', async () => {
    const fetchImpl = vi.fn(async (url: string | URL | Request) => {
      if (String(url).endsWith('/dev/token')) {
        return new Response(JSON.stringify({ access_token: 'v1.abc.def', token_type: 'bearer', expires_in: 3600 }));
      }
      return new Response(JSON.stringify({ status: 'ok', mode: 'mock', storage: 'memory', model: 'mock' }));
    });
    const getToken = createDevTokenProvider('http://gw.test', 'alice', fetchImpl as unknown as typeof fetch);
    const transport = createHttpTransport({ baseUrl: 'http://gw.test', enableWebSocket: false, fetchImpl: fetchImpl as unknown as typeof fetch, getToken });
    await transport.getReadiness();
    await transport.getReadiness();
    const tokenCalls = fetchImpl.mock.calls.filter(([u]) => String(u).endsWith('/dev/token'));
    expect(tokenCalls).toHaveLength(1);
    expect(JSON.parse(String((tokenCalls[0] as unknown as [string, RequestInit])[1].body))).toEqual({ user_id: 'alice' });
    const readyCall = fetchImpl.mock.calls.find(([u]) => String(u).endsWith('/health/ready')) as unknown as [string, RequestInit];
    expect((readyCall[1].headers as Record<string, string>).Authorization).toBe('Bearer v1.abc.def');
  });

  it('accepts a 503 "degraded" readiness body instead of calling the gateway unreachable', async () => {
    const fetchImpl = vi.fn(async () => new Response(JSON.stringify({ status: 'degraded', mode: 'mock', storage: 'postgres', model: 'mock' }), { status: 503 }));
    const transport = createHttpTransport({ baseUrl: '', enableWebSocket: false, fetchImpl: fetchImpl as unknown as typeof fetch });
    await expect(transport.getReadiness()).resolves.toMatchObject({ status: 'degraded' });
  });

  it('maps 401 to an unauthorized error', async () => {
    const fetchImpl = vi.fn(async () => new Response(JSON.stringify({ detail: 'invalid or expired token' }), { status: 401 }));
    const transport = createHttpTransport({ baseUrl: '', enableWebSocket: false, fetchImpl: fetchImpl as unknown as typeof fetch });
    await expect(transport.getTask('x')).rejects.toMatchObject({ kind: 'unauthorized', status: 401 });
  });
});
