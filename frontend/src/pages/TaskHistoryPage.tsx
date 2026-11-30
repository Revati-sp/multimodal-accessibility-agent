import { useEffect, useRef, useState } from 'react';
import type { JournalResponse, SummaryResponse } from '../api/contracts';
import { explainError } from '../api/errors';
import { TASK_STATUS_TEXT } from '../accessibility/announcements';
import { usePageFocus } from '../accessibility/focusManagement';
import { ErrorNotice } from '../components/ErrorNotice';
import { JournalView } from '../components/JournalView';
import { StatusBadge } from '../components/StatusBadge';
import type { Transport } from '../transport/types';
import { sessionTimings } from '../accessibility/metrics';

export interface SessionTask {
  task_id: string;
  instruction: string;
}

interface TaskHistoryPageProps {
  transport: Transport;
  sessionTasks: SessionTask[];
  selectedId: string | undefined;
  focusHeading?: boolean;
}

export function TaskHistoryPage({ transport, sessionTasks, selectedId, focusHeading = true }: TaskHistoryPageProps) {
  const headingRef = useRef<HTMLHeadingElement>(null);
  usePageFocus(headingRef, 'Task history', focusHeading);
  const [journal, setJournal] = useState<JournalResponse>();
  const [summary, setSummary] = useState<SummaryResponse>();
  const [error, setError] = useState<unknown>();
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!selectedId) return;
    let cancelled = false;
    setLoading(true);
    setError(undefined);
    setJournal(undefined);
    setSummary(undefined);
    Promise.all([transport.getJournal(selectedId), transport.getSummary(selectedId)])
      .then(([j, s]) => {
        if (cancelled) return;
        setJournal(j);
        setSummary(s);
      })
      .catch((e: unknown) => !cancelled && setError(e))
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
  }, [transport, selectedId]);

  return (
    <>
      <h1 ref={headingRef} tabIndex={-1}>
        Task history
      </h1>
      <p>
        Tasks started in this browser tab. The backend does not yet offer a way to list earlier tasks, so tasks from other
        sessions are not shown.
      </p>
      <section className="card" aria-labelledby="tasks-heading">
        <h2 id="tasks-heading">Tasks this session</h2>
        {sessionTasks.length === 0 ? (
          <p>
            No tasks yet. <a href="#/">Start a new task</a>.
          </p>
        ) : (
          <ul className="task-list">
            {[...sessionTasks].reverse().map((t) => (
              <li key={t.task_id}>
                <p className="task-list-title">{t.instruction}</p>
                <p className="muted">
                  Task ID <code>{t.task_id}</code>
                </p>
                <p className="link-row">
                  <a href={`#/history/${encodeURIComponent(t.task_id)}`} aria-current={t.task_id === selectedId ? 'true' : undefined}>
                    View journal<span className="visually-hidden"> for: {t.instruction}</span>
                  </a>
                  <a href={`#/tasks/${encodeURIComponent(t.task_id)}`}>
                    Open progress<span className="visually-hidden"> for: {t.instruction}</span>
                  </a>
                </p>
              </li>
            ))}
          </ul>
        )}
      </section>

      {selectedId && loading && <p role="status">Loading journal…</p>}
      {selectedId && error !== undefined && <ErrorNotice {...explainError(error, 'load')} />}
      {summary && (
        <section className="card" aria-labelledby="history-summary-heading">
          <h2 id="history-summary-heading">Summary</h2>
          <p>
            <StatusBadge tone={TASK_STATUS_TEXT[summary.status].tone} label={TASK_STATUS_TEXT[summary.status].label} /> Plan version{' '}
            {summary.plan_version}
          </p>
          <p>{summary.summary}</p>
        </section>
      )}
      {journal && <JournalView entries={journal.journal} headingId="history-journal-heading" heading="Journal" />}
      <EvaluationTimings sessionTasks={sessionTasks} />
    </>
  );
}

/** Study measurements for docs/user-study-protocol.md. Local to this tab; never sent anywhere. */
function EvaluationTimings({ sessionTasks }: { sessionTasks: SessionTask[] }) {
  const byId = new Map(sessionTimings().map((t) => [t.taskId, t]));
  const rows = sessionTasks.map((t) => ({ task: t, timing: byId.get(t.task_id) })).filter((r) => r.timing);
  return (
    <details className="card evaluation">
      <summary>Evaluation timings (this browser tab)</summary>
      <p className="muted">
        For the accessibility study protocol. Measured in this browser and kept only in this tab. In demo mode the numbers
        include simulated delays, so they say nothing about real backend speed.
      </p>
      {rows.length === 0 ? (
        <p>No timings recorded yet.</p>
      ) : (
        // A scrollable region must be keyboard-focusable so it can be scrolled without a mouse (axe: scrollable-region-focusable).
        // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex
        <div className="table-scroll" role="region" aria-label="Timings per task" tabIndex={0}>
        <table>
          <caption className="visually-hidden">Timings per task</caption>
          <thead>
            <tr>
              <th scope="col">Task</th>
              <th scope="col">Submit to first status announcement</th>
              <th scope="col">Spoken status on</th>
              <th scope="col">Control acknowledgements</th>
            </tr>
          </thead>
          <tbody>
            {rows.map(({ task, timing }) => (
              <tr key={task.task_id}>
                <th scope="row">{task.instruction}</th>
                <td>{timing?.firstAnnouncementMs !== undefined ? `${timing.firstAnnouncementMs} ms` : 'Not recorded'}</td>
                <td>{timing?.speechOnAtFirstAnnouncement === undefined ? 'Not recorded' : timing.speechOnAtFirstAnnouncement ? 'Yes' : 'No'}</td>
                <td>{timing && timing.controlAcks.length ? timing.controlAcks.map((a) => `${a.kind} ${a.ms} ms`).join(', ') : 'None'}</td>
              </tr>
            ))}
          </tbody>
        </table>
        </div>
      )}
    </details>
  );
}
