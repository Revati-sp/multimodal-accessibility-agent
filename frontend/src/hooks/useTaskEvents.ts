/**
 * Subscribes to task events for ONE task.
 *  - Validates every message against TaskEvent schema 1.0.0; unsupported versions are surfaced.
 *  - Ignores events for other tasks.
 *  - Deduplicates by event_id, so reconnect/replay never duplicates displayed events.
 *  - Re-reads the task over HTTP whenever the stream (re)connects, as the gateway requires.
 *  - Polls instead if the transport has no stream or the stream stops (e.g. gateway close 4503).
 */
import { useEffect, useRef, useState } from 'react';
import { parseTaskEvent, type TaskEvent } from '../api/contracts';
import { SchemaVersionError } from '../api/errors';
import type { StreamStatus, StreamStopReason, Transport } from '../transport/types';

export interface UseTaskEventsOptions {
  onEvent?(event: TaskEvent): void;
  /** Called on each poll and whenever the stream (re)connects: re-read the task. */
  onPoll?(): void;
  pollIntervalMs?: number;
}

export interface UseTaskEventsResult {
  events: TaskEvent[];
  status: StreamStatus;
  /** Last rejected message (schema version or contract error). */
  streamError: unknown;
  rejectedCount: number;
  /** Why the live stream stopped and the client fell back to polling, if it did. */
  stopReason: StreamStopReason | undefined;
}

export function useTaskEvents(transport: Transport, taskId: string, options: UseTaskEventsOptions = {}): UseTaskEventsResult {
  const [events, setEvents] = useState<TaskEvent[]>([]);
  const [status, setStatus] = useState<StreamStatus>('idle');
  const [streamError, setStreamError] = useState<unknown>();
  const [rejectedCount, setRejectedCount] = useState(0);
  const [stopReason, setStopReason] = useState<StreamStopReason>();
  const handlers = useRef(options);
  handlers.current = options;
  const pollIntervalMs = options.pollIntervalMs ?? 3000;

  useEffect(() => {
    const seen = new Set<string>();
    let pollTimer: ReturnType<typeof setInterval> | undefined;
    let polling = false;
    setEvents([]);
    setStreamError(undefined);
    setRejectedCount(0);
    setStopReason(undefined);

    const startPolling = () => {
      if (pollTimer) return;
      polling = true;
      setStatus('polling');
      pollTimer = setInterval(() => handlers.current.onPoll?.(), pollIntervalMs);
    };

    const stream = transport.openEventStream(taskId, {
      onMessage(raw) {
        // Ignore other tasks before validating (one session socket may carry many tasks).
        if (typeof raw === 'object' && raw !== null && 'task_id' in raw && (raw as { task_id: unknown }).task_id !== taskId) return;
        let event: TaskEvent;
        try {
          event = parseTaskEvent(raw);
        } catch (e) {
          setStreamError(e);
          setRejectedCount((n) => n + 1);
          if (e instanceof SchemaVersionError) setStatus('schema-error');
          return;
        }
        if (event.task_id !== taskId || seen.has(event.event_id)) return;
        seen.add(event.event_id);
        setStatus((s) => (s === 'schema-error' ? 'connected' : s));
        setEvents((prev) => [...prev, event]);
        handlers.current.onEvent?.(event);
      },
      onStatus(next) {
        if (polling) return; // stream has stopped for good; keep showing "polling"
        setStatus(next);
        if (next === 'connected') handlers.current.onPoll?.(); // catch up on state after (re)connect
      },
      onStopped(reason) {
        setStopReason(reason);
        startPolling();
      },
    });

    if (!stream) startPolling();
    return () => {
      clearInterval(pollTimer);
      stream?.close();
    };
  }, [transport, taskId, pollIntervalMs]);

  return { events, status, streamError, rejectedCount, stopReason };
}
