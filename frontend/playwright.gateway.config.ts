import { defineConfig, devices } from '@playwright/test';

// GATEWAY-MODE integration tests: the app talks to a REAL gateway process (default
// http://127.0.0.1:8000) through the Vite dev proxy, using the /ws/session live channel and a dev
// login. They are skipped unless GATEWAY_E2E=1, because they need that gateway (and, for the
// durable checks, PostgreSQL + Redis) running. See docs/integration-handoff.md for the setup.
// The gateway does not dispatch steps to the execution service yet, so no step is executed here.
const PORT = 5175;

export default defineConfig({
  testDir: './e2e-gateway',
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [['list']],
  timeout: 30_000,
  use: {
    baseURL: `http://127.0.0.1:${PORT}`,
    video: 'off',
    trace: 'off',
    screenshot: 'off',
    reducedMotion: 'reduce',
  },
  projects: [{ name: 'gateway-chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: process.env.GATEWAY_E2E === '1'
    ? {
        command: `npx vite --port ${PORT} --strictPort`,
        url: `http://127.0.0.1:${PORT}`,
        reuseExistingServer: false,
        timeout: 60_000,
        env: {
          VITE_TRANSPORT_MODE: 'http',
          VITE_ENABLE_WEBSOCKET: 'true',
          VITE_DEV_AUTH_USER: process.env.GATEWAY_E2E_USER ?? 'e2e-alice',
          VITE_PROXY_TARGET: process.env.GATEWAY_URL ?? 'http://127.0.0.1:8000',
          VITE_POLL_INTERVAL_MS: '1000',
        },
      }
    : undefined,
});
