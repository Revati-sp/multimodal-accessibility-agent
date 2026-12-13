/**
 * GATEWAY-MODE integration tests: the app runs against a REAL gateway process
 * (services/gateway, with the orchestrator's task store behind it), not the in-browser demo backend.
 *
 * Skipped unless GATEWAY_E2E=1 (they need that gateway running; see
 * docs/integration-handoff.md, "Gateway-mode browser tests"). What they prove: the frontend's
 * typed client, dev login, ownership scoping, pause/resume/stop, correction to plan version 2,
 * and reload all work against the real gateway. What they do NOT prove: step execution,
 * verification or live TaskEvents, because the gateway does not dispatch steps to the execution
 * service yet, so tasks never leave CREATED/PAUSED and no event is published.
 */
import { expect, test, type Page } from '@playwright/test';
import { expectNoSeriousA11yViolations, tabTo } from '../e2e/helpers';

const GATEWAY = process.env.GATEWAY_URL ?? 'http://127.0.0.1:8000';

test.skip(process.env.GATEWAY_E2E !== '1', 'needs a running gateway: set GATEWAY_E2E=1 (see docs/integration-handoff.md)');

async function createTask(page: Page, instruction: string): Promise<string> {
  await page.goto('/');
  await page.getByLabel('Task instruction').fill(instruction);
  await page.getByRole('button', { name: 'Start task' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Task progress' })).toBeVisible();
  await expect(page).toHaveURL(/#\/tasks\/[0-9a-f-]{36}$/);
  return page.url().split('/').pop() as string;
}

test('banner names the real gateway and matches whether calendar writes are real', async ({ page }) => {
  await page.goto('/');
  const banner = page.getByTestId('mode-banner');
  await expect(banner).toContainText('Connected to the AccessPilot gateway');
  const text = await banner.innerText();
  if (text.includes('real Google Calendar')) {
    expect(text).not.toContain('no real external actions run');
  } else {
    expect(text).toContain('no real external actions run');
  }
  if (process.env.GATEWAY_E2E_STORAGE) await expect(banner).toContainText(`storage “${process.env.GATEWAY_E2E_STORAGE}”`);
});

test('keyboard-only: create a task; the gateway plan is shown and nothing is claimed as done', async ({ page }) => {
  await page.goto('/');
  await tabTo(page, page.getByLabel('Task instruction'));
  await page.keyboard.type('Create a reminder for my CS 601 essay deadline');
  await tabTo(page, page.getByRole('button', { name: 'Start task' }));
  await page.keyboard.press('Enter');

  await expect(page.getByRole('heading', { level: 1, name: 'Task progress' })).toBeFocused();
  await expect(page.getByRole('heading', { name: 'Plan, version 1' })).toBeVisible();
  await expect(page.locator('li.step')).toHaveCount(3);
  await expect(page.locator('.kv-row', { hasText: 'Status' }).first()).toContainText('Created');
  // Truthful status: the gateway does not execute steps, so nothing may look executed or verified.
  await expect(page.getByText('0 of 3 steps verified', { exact: false })).toBeVisible();
  await expect(page.locator('li.step .badge', { hasText: /Verified/ })).toHaveCount(0);
  await expect(page.getByText(/Completed and verified/)).toHaveCount(0);
  await expect(page.getByRole('region', { name: 'Task journal' })).toContainText('no external action executed');

  // The update channel is either live (/ws/session) or an announced polling fallback, never silent.
  const stream = page.getByTestId('stream-status');
  await expect(stream).toContainText(/Receiving task updates|Checking the backend every/);
  test.info().annotations.push({ type: 'update channel', description: await stream.innerText() });
});

test('pause, resume, then correct to plan version 2; the corrected plan survives a reload', async ({ page }) => {
  await createTask(page, 'Create a reminder for my CS 601 essay deadline');
  const feedback = page.getByTestId('control-feedback');

  await page.getByRole('button', { name: 'Pause', exact: true }).click();
  await expect(feedback).toContainText('Backend confirmed pause request. Task status: Paused.');
  await page.getByRole('button', { name: 'Resume' }).click();
  await expect(feedback).toContainText('Backend confirmed resume request.');

  await page.getByRole('button', { name: 'Change instruction' }).click();
  await page.getByLabel('New or corrected instruction').fill('Actually change it to Thursday at 4 pm');
  await page.getByRole('button', { name: 'Send change' }).click();
  await expect(page.getByRole('heading', { name: 'Plan, version 2' })).toBeFocused();

  await page.reload();
  await expect(page.getByRole('heading', { name: 'Plan, version 2' })).toBeVisible();
  const journal = page.getByRole('region', { name: 'Task journal' });
  await expect(journal).toContainText('Control request: PAUSE');
  await expect(journal).toContainText('Control request: CORRECT');
});

test('stop is confirmed by the backend and further controls are refused', async ({ page }) => {
  await createTask(page, 'Remind me of my deadline');
  await page.getByRole('button', { name: 'Stop' }).click();
  await expect(page.getByTestId('control-feedback')).toContainText('Backend confirmed stop request. Task status: Stopped.');
  await expect(page.getByRole('button', { name: 'Pause', exact: true })).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Resume' })).toBeDisabled();
});

test("another user's task is not shown (gateway ownership check)", async ({ page, request }) => {
  const token = await request.post(`${GATEWAY}/dev/token`, { data: { user_id: 'e2e-bob' } });
  expect(token.ok(), 'POST /dev/token needs APP_ENV=dev on the gateway').toBeTruthy();
  const { access_token } = (await token.json()) as { access_token: string };
  const created = await request.post(`${GATEWAY}/api/v1/tasks`, {
    headers: { Authorization: `Bearer ${access_token}` },
    data: { instruction: "Bob's private reminder", timezone: 'America/Los_Angeles', mode: 'mock' },
  });
  expect(created.status()).toBe(201);
  const { task_id } = (await created.json()) as { task_id: string };

  await page.goto(`/#/tasks/${task_id}`);
  await expect(page.getByText('Not found').first()).toBeVisible();
  await expect(page.getByText("Bob's private reminder")).toHaveCount(0);
});

test('task progress page has no serious axe violations in gateway mode', async ({ page }) => {
  await createTask(page, 'Create a reminder for my CS 601 essay deadline');
  await expect(page.getByRole('heading', { name: 'Plan, version 1' })).toBeVisible();
  await expectNoSeriousA11yViolations(page, 'task progress (gateway mode)');
});
