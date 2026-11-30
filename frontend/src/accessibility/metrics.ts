/**
 * In-memory timings for the accessibility study protocol (docs/user-study-protocol.md):
 * time from submitting a task to its first status announcement, and pause/stop/resume
 * acknowledgement latency. Kept only in this browser tab; never sent anywhere or stored.
 *
 * In demo mode these numbers include the simulated backend's artificial delays, so they are
 * not evidence of real backend performance.
 */
export interface TaskTimings {
  taskId: string;
  submittedAt?: number;
  firstAnnouncementMs?: number;
  speechOnAtFirstAnnouncement?: boolean;
  controlAcks: { kind: string; ms: number }[];
}

const timings = new Map<string, TaskTimings>();
const now = () => (typeof performance !== 'undefined' ? performance.now() : Date.now());

function entry(taskId: string): TaskTimings {
  let t = timings.get(taskId);
  if (!t) {
    t = { taskId, controlAcks: [] };
    timings.set(taskId, t);
  }
  return t;
}

export function clock(): number {
  return now();
}

export function markTaskSubmitted(taskId: string, submittedAt: number): void {
  entry(taskId).submittedAt = submittedAt;
}

export function markAnnouncement(taskId: string, speechOn: boolean): void {
  const t = entry(taskId);
  if (t.firstAnnouncementMs !== undefined || t.submittedAt === undefined) return;
  t.firstAnnouncementMs = Math.round(now() - t.submittedAt);
  t.speechOnAtFirstAnnouncement = speechOn;
}

export function recordControlAck(taskId: string, kind: string, ms: number): void {
  entry(taskId).controlAcks.push({ kind, ms: Math.round(ms) });
}

export function sessionTimings(): TaskTimings[] {
  return [...timings.values()].map((t) => ({ ...t, controlAcks: [...t.controlAcks] }));
}

/** Test helper. */
export function resetTimings(): void {
  timings.clear();
}
