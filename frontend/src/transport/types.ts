import type {
  ApprovalRequest,
  ApprovalResponse,
  InterruptRequest,
  JournalResponse,
  ReadinessResponse,
  SummaryResponse,
  TaskCreate,
  TaskView,
} from '../api/contracts';

export type TransportMode = 'mock' | 'http';

/** Deterministic demo scenarios; only the mock transport understands them. Never sent to the backend. */
export type DemoScenario = 'standard' | 'timeout-after-save' | 'stale-approval' | 'sign-in-required' | 'network-error';

export interface CreateTaskOptions {
  demoScenario?: DemoScenario;
}

export type StreamStatus =
  | 'connecting'
  | 'connected'
  | 'reconnecting'
  | 'disconnected'
  | 'schema-error'
  | 'polling' // no stream (or it stopped); client polls the documented GET endpoint
  | 'idle';

/**
 * Why a stream stopped for good. Mirrors the gateway's /ws/session close codes:
 * 4401 auth, 4404 unknown task / not yours, 4400 bad message, 4429 too many subscriptions,
 * 4503 stream unavailable. `gave-up` = repeated reconnect failures.
 */
export type StreamStopReason = 'auth' | 'not-found' | 'bad-message' | 'too-many' | 'unavailable' | 'gave-up';

export interface EventStreamHandlers {
  /** Raw, unvalidated message. The consumer validates schema_version and task_id. */
  onMessage(raw: unknown): void;
  onStatus(status: 'connecting' | 'connected' | 'reconnecting' | 'disconnected'): void;
  /** The stream will not reconnect; the consumer should fall back to polling. */
  onStopped?(reason: StreamStopReason): void;
}

export interface EventStream {
  close(): void;
}

export interface Transport {
  readonly mode: TransportMode;
  /** Human-readable label of what the stream really is (for honesty in the UI). */
  readonly streamLabel: string;
  createTask(request: TaskCreate, options?: CreateTaskOptions): Promise<TaskView>;
  getTask(taskId: string): Promise<TaskView>;
  getJournal(taskId: string): Promise<JournalResponse>;
  getSummary(taskId: string): Promise<SummaryResponse>;
  interrupt(taskId: string, request: InterruptRequest): Promise<TaskView>;
  submitApproval(taskId: string, stepId: string, request: ApprovalRequest): Promise<ApprovalResponse>;
  getReadiness(): Promise<ReadinessResponse>;
  /** Opens an event stream for one task. Returns null when no stream exists (then the client polls). */
  openEventStream(taskId: string, handlers: EventStreamHandlers): EventStream | null;
}
