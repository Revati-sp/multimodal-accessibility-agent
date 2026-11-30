import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { TASK_STATUSES, type TaskStatus, type TaskView } from '../src/api/contracts';
import { TASK_STATUS_TEXT } from '../src/accessibility/announcements';
import { resetTimings, sessionTimings } from '../src/accessibility/metrics';
import { buildTaskView, taskFixtures } from '../src/fixtures/mockTasks';
import { HumanTakeoverPage } from '../src/pages/HumanTakeoverPage';
import { TaskHistoryPage } from '../src/pages/TaskHistoryPage';
import { TaskProgressPage } from '../src/pages/TaskProgressPage';
import type { SpeechInputAdapter } from '../src/speech/speechInput';
import { fakeSpeech, fakeTransport, renderWithAnnouncer, type FakeTransport } from './helpers';

afterEach(() => resetTimings());

/** Speech adapter that "hears" the given words when started. */
function hearing(words: string): SpeechInputAdapter {
  return {
    id: 'browser',
    label: 'test',
    supported: true,
    start(cb) {
      setTimeout(() => {
        cb.onStart();
        cb.onFinal(words);
        cb.onEnd();
      }, 0);
      return { stop() {}, abort() {} };
    },
  };
}

const awaiting: TaskView = {
  ...taskFixtures.awaitingApproval,
  journal: [{ kind: 'approval.requested', step_id: 'create-event', plan_version: 1 }],
};

async function renderProgress(transport: FakeTransport, adapter?: SpeechInputAdapter, speech = fakeSpeech()) {
  const user = userEvent.setup();
  renderWithAnnouncer(
    <TaskProgressPage transport={transport} taskId="demo-task-fixture" pollIntervalMs={60000} {...(adapter ? { browserAdapter: adapter } : {})} />,
    speech,
  );
  await screen.findByRole('heading', { level: 2, name: 'Overview' });
  return { user, speech };
}

describe('voice and typed commands on Task Progress', () => {
  it('a spoken "pause" is sent immediately and speech output is stopped first', async () => {
    const transport = fakeTransport(taskFixtures.executing, { interrupt: vi.fn(async () => taskFixtures.paused) });
    const { user, speech } = await renderProgress(transport, hearing('hold on'));
    await user.click(screen.getByRole('button', { name: /Speak a command/ }));
    expect(speech.stop).toHaveBeenCalled();
    await waitFor(() => expect(transport.interrupt).toHaveBeenCalledWith('demo-task-fixture', { kind: 'PAUSE' }));
    expect(await screen.findByTestId('command-feedback')).toHaveTextContent('Heard: “hold on”.');
  });

  it('a typed "stop" is honoured', async () => {
    const transport = fakeTransport(taskFixtures.executing, { interrupt: vi.fn(async () => taskFixtures.cancelled) });
    const { user } = await renderProgress(transport);
    await user.type(screen.getByLabelText('Command'), 'stop{Enter}');
    expect(transport.interrupt).toHaveBeenCalledWith('demo-task-fixture', { kind: 'STOP' });
  });

  it('"approve" opens the approval review and does not submit anything', async () => {
    const transport = fakeTransport(awaiting);
    const { user } = await renderProgress(transport);
    await user.type(screen.getByLabelText('Command'), 'approve{Enter}');
    expect(screen.getByRole('dialog', { name: 'Approve this action?' })).toBeInTheDocument();
    expect(transport.submitApproval).not.toHaveBeenCalled();
  });

  it('a spoken correction opens the form pre-filled for review and is not sent', async () => {
    const transport = fakeTransport(taskFixtures.paused);
    const { user } = await renderProgress(transport, hearing('Actually change it to Thursday at 4 pm'));
    await user.click(screen.getByRole('button', { name: /Speak a command/ }));
    const field = await screen.findByLabelText('New or corrected instruction');
    expect(field).toHaveValue('Actually change it to Thursday at 4 pm');
    expect(transport.interrupt).not.toHaveBeenCalled();
  });

  it('words that are not a command send nothing and say so', async () => {
    const transport = fakeTransport(taskFixtures.executing);
    const { user } = await renderProgress(transport);
    await user.type(screen.getByLabelText('Command'), 'the weather is nice{Enter}');
    expect(screen.getByTestId('command-feedback')).toHaveTextContent('is not a command, so nothing was sent');
    expect(transport.interrupt).not.toHaveBeenCalled();
  });

  it('"Review steps" moves focus to the plan', async () => {
    const { user } = await renderProgress(fakeTransport(taskFixtures.executing));
    await user.click(screen.getByRole('button', { name: 'Review steps' }));
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Plan, version 1' })).toHaveFocus());
  });

  it('records pause acknowledgement time and shows it', async () => {
    const transport = fakeTransport(taskFixtures.executing, { interrupt: vi.fn(async () => taskFixtures.paused) });
    const { user } = await renderProgress(transport);
    await user.click(screen.getByRole('button', { name: 'Pause' }));
    expect(await screen.findByText(/Confirmed in \d+ ms/)).toBeInTheDocument();
    expect(sessionTimings()[0]?.controlAcks[0]?.kind).toBe('PAUSE');
  });
});

describe('human takeover (risk tier T3)', () => {
  const t3Paused: TaskView = (() => {
    const v = buildTaskView('PAUSED', { stepStatuses: ['BLOCKED', 'PENDING', 'PENDING'] });
    v.plan.steps[0] = { ...v.plan.steps[0]!, risk_tier: 'T3' };
    return v;
  })();

  it('progress page points to the takeover page for a blocked T3 step', async () => {
    await renderProgress(fakeTransport(t3Paused));
    const region = screen.getByRole('region', { name: /Sign-in needed/ });
    expect(within(region).getByRole('link', { name: 'Sign in yourself' })).toHaveAttribute('href', '#/tasks/demo-task-fixture/takeover');
  });

  it('no takeover notice for ordinary paused tasks', async () => {
    await renderProgress(fakeTransport(taskFixtures.paused));
    expect(screen.queryByRole('region', { name: /Sign-in needed/ })).not.toBeInTheDocument();
  });

  it('takeover page never asks for a password and resumes only through the backend', async () => {
    const transport = fakeTransport(t3Paused, { interrupt: vi.fn(async () => ({ ...t3Paused, status: 'READY' as const })) });
    const user = userEvent.setup();
    renderWithAnnouncer(<HumanTakeoverPage transport={transport} taskId="demo-task-fixture" />);
    expect(await screen.findByText(/never types, stores or sees your\s+password/)).toBeInTheDocument();
    expect(document.querySelector('input[type="password"]')).toBeNull();
    await user.click(screen.getByRole('button', { name: 'I have finished signing in' }));
    expect(transport.interrupt).toHaveBeenCalledWith('demo-task-fixture', { kind: 'RESUME' });
    expect(await screen.findByTestId('takeover-result')).toHaveTextContent('Backend confirmed resume request. Task status: Ready.');
  });
});

describe('every frozen task status renders with text, not colour alone', () => {
  const byStatus: Record<TaskStatus, TaskView> = {
    CREATED: taskFixtures.created,
    PLANNING: taskFixtures.planning,
    READY: taskFixtures.ready,
    EXECUTING: taskFixtures.executing,
    VERIFYING: taskFixtures.verifying,
    AWAITING_APPROVAL: taskFixtures.awaitingApproval,
    PAUSED: taskFixtures.paused,
    RECOVERING: taskFixtures.recovering,
    COMPLETED: taskFixtures.completed,
    ESCALATED: taskFixtures.unknownOutcome,
    FAILED: taskFixtures.failed,
    CANCELLED: taskFixtures.cancelled,
  };

  it('has a fixture for each of the 12 statuses', () => {
    expect(Object.keys(byStatus).sort()).toEqual([...TASK_STATUSES].sort());
  });

  it.each([...TASK_STATUSES])('%s', async (status) => {
    await renderProgress(fakeTransport(byStatus[status]));
    const overview = screen.getByRole('region', { name: 'Overview' });
    expect(within(overview).getByText(TASK_STATUS_TEXT[status].label, { selector: '.badge' })).toBeInTheDocument();
    expect(within(overview).getByText(new RegExp(TASK_STATUS_TEXT[status].description.slice(0, 20)))).toBeInTheDocument();
    const completedNotice = screen.queryByText(/the backend confirmed every step with an independent check/);
    if (status === 'COMPLETED') expect(completedNotice).toBeInTheDocument();
    else expect(completedNotice).not.toBeInTheDocument();
  });
});

describe('evaluation timings on History', () => {
  it('lists timings for tasks of this tab', async () => {
    const { markTaskSubmitted, recordControlAck } = await import('../src/accessibility/metrics');
    markTaskSubmitted('t-1', 0);
    recordControlAck('t-1', 'PAUSE', 120);
    const transport = fakeTransport(taskFixtures.created);
    render(<TaskHistoryPage transport={transport} sessionTasks={[{ task_id: 't-1', instruction: 'Remind me' }]} selectedId={undefined} />);
    act(() => screen.getByText('Evaluation timings (this browser tab)').click());
    expect(screen.getByRole('rowheader', { name: 'Remind me' })).toBeInTheDocument();
    expect(screen.getByText('PAUSE 120 ms')).toBeInTheDocument();
  });
});
