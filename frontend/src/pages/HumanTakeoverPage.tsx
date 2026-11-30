/**
 * Human takeover for authentication steps (risk tier T3: credentials, CAPTCHA).
 *
 * docs/state-and-safety.md: "T3 credentials, CAPTCHA, payment, high-impact actions: pause for direct
 * human control; no automated bypass." AccessPilot never types, stores or receives passwords and
 * never solves CAPTCHAs. The user signs in themselves, then tells the backend to resume. The
 * backend, not this page, decides whether the task can continue.
 */
import { useRef, useState } from 'react';
import type { TaskStep } from '../api/contracts';
import { explainError } from '../api/errors';
import { ACTION_LABELS, TASK_STATUS_TEXT } from '../accessibility/announcements';
import { usePageFocus } from '../accessibility/focusManagement';
import { ErrorNotice } from '../components/ErrorNotice';
import { StatusBadge } from '../components/StatusBadge';
import { APPLICATION_LABELS } from '../components/TaskStep';
import { useTask } from '../hooks/useTask';
import { takeoverStep } from '../state/taskDerivations';
import type { Transport } from '../transport/types';

/** Only http(s) links supplied by the backend are offered; anything else is shown as text. */
function safeUrl(step: TaskStep): string | undefined {
  const v = step.arguments.url ?? step.arguments.portal_url;
  if (typeof v !== 'string') return undefined;
  try {
    const u = new URL(v);
    return u.protocol === 'https:' || u.protocol === 'http:' ? u.toString() : undefined;
  } catch {
    return undefined;
  }
}

interface HumanTakeoverPageProps {
  transport: Transport;
  taskId: string;
  focusHeading?: boolean;
}

export function HumanTakeoverPage({ transport, taskId, focusHeading = true }: HumanTakeoverPageProps) {
  const headingRef = useRef<HTMLHeadingElement>(null);
  usePageFocus(headingRef, 'Sign in yourself', focusHeading);
  const { task, loading, error, accept } = useTask(transport, taskId);
  const [pending, setPending] = useState<'RESUME' | 'STOP' | null>(null);
  const [result, setResult] = useState<string>();
  const [actionError, setActionError] = useState<{ title: string; message: string }>();

  const send = async (kind: 'RESUME' | 'STOP') => {
    setPending(kind);
    setActionError(undefined);
    try {
      const view = await transport.interrupt(taskId, { kind });
      accept(view);
      setResult(`Backend confirmed ${kind.toLowerCase()} request. Task status: ${TASK_STATUS_TEXT[view.status].label}.`);
    } catch (e) {
      setActionError(explainError(e, 'control'));
    } finally {
      setPending(null);
    }
  };

  const step = task ? takeoverStep(task) : undefined;
  const progressHref = `#/tasks/${encodeURIComponent(taskId)}`;

  return (
    <>
      <h1 ref={headingRef} tabIndex={-1}>
        Sign in yourself
      </h1>
      {loading && !task && <p role="status">Loading task…</p>}
      {error !== undefined && !task && <ErrorNotice {...explainError(error, 'load')} focusOnMount />}
      {task && (
        <>
          {transport.mode === 'mock' && (
            <p className="notice notice-demo">Demo mode: this sign-in step is simulated. There is no real portal to sign in to.</p>
          )}
          <section className="card" aria-labelledby="why-heading">
            <h2 id="why-heading">Why you are asked to do this</h2>
            <p>
              This step needs a password, a CAPTCHA or another security check. AccessPilot never types, stores or sees your
              password, and never tries to solve or get around a CAPTCHA. You stay in control of signing in.
            </p>
            {step ? (
              <dl className="kv">
                <div className="kv-row">
                  <dt>Step</dt>
                  <dd>{ACTION_LABELS[step.action]}</dd>
                </div>
                <div className="kv-row">
                  <dt>Application</dt>
                  <dd>{APPLICATION_LABELS[step.application]}</dd>
                </div>
                <div className="kv-row">
                  <dt>Task status</dt>
                  <dd>
                    <StatusBadge tone={TASK_STATUS_TEXT[task.status].tone} label={TASK_STATUS_TEXT[task.status].label} />
                  </dd>
                </div>
              </dl>
            ) : (
              <p className="notice notice-info">
                No sign-in step is waiting for this task right now. <a href={progressHref}>Back to task progress</a>.
              </p>
            )}
          </section>

          {step && (
            <section className="card" aria-labelledby="steps-heading">
              <h2 id="steps-heading">What to do</h2>
              <ol className="takeover-steps">
                <li>
                  {safeUrl(step) ? (
                    <>
                      Open{' '}
                      <a href={safeUrl(step)} target="_blank" rel="noopener noreferrer">
                        {APPLICATION_LABELS[step.application]} (opens in a new tab)
                      </a>
                      .
                    </>
                  ) : (
                    <>Open {APPLICATION_LABELS[step.application]} yourself in another tab or window.</>
                  )}
                </li>
                <li>Sign in, including any CAPTCHA or two-factor check. Use your own password manager or assistive technology as usual.</li>
                <li>Come back to this page and choose “I have finished signing in”.</li>
              </ol>
              <p className="muted">
                If a CAPTCHA is not accessible to you, ask the site for an accessible alternative or for help from someone you
                trust. AccessPilot will wait; nothing continues until you choose.
              </p>
              <div className="button-row">
                <button type="button" className="primary" onClick={() => void send('RESUME')} disabled={pending !== null || task.status !== 'PAUSED'}>
                  {pending === 'RESUME' ? 'Telling AccessPilot…' : 'I have finished signing in'}
                </button>
                <button type="button" className="danger" onClick={() => void send('STOP')} disabled={pending !== null}>
                  {pending === 'STOP' ? 'Stopping…' : 'Stop task'}
                </button>
              </div>
              {task.status !== 'PAUSED' && (
                <p className="hint">“I have finished signing in” is available when the task is paused for you.</p>
              )}
            </section>
          )}
          {result && (
            <p className="notice notice-info" data-testid="takeover-result">
              {result} <a href={progressHref}>Back to task progress</a>
            </p>
          )}
          {actionError && <ErrorNotice title={actionError.title} message={actionError.message} focusOnMount />}
          <p>
            <a href={progressHref}>Back to task progress</a>
          </p>
        </>
      )}
    </>
  );
}
