import type { TokenProvider } from './api/client';
import { ApiError, errorFromStatus } from './api/errors';
import { createHttpTransport } from './transport/httpTransport';
import { createMockTransport } from './transport/mockTransport';
import type { Transport, TransportMode } from './transport/types';

export interface AppConfig {
  transportMode: TransportMode;
  apiBaseUrl: string;
  enableWebSocket: boolean;
  pollIntervalMs: number;
  mockStepDelayMs: number;
  /** DEV ONLY: test user for the gateway's POST /dev/token. Unset = no token (AUTH_MODE=optional). */
  devAuthUser: string | undefined;
}

function num(value: string | undefined, fallback: number): number {
  const n = Number(value);
  return value !== undefined && value !== '' && Number.isFinite(n) && n >= 0 ? n : fallback;
}

export function readConfig(env: Record<string, string | undefined> = import.meta.env): AppConfig {
  return {
    transportMode: env.VITE_TRANSPORT_MODE === 'http' ? 'http' : 'mock',
    apiBaseUrl: env.VITE_API_BASE_URL ?? '',
    enableWebSocket: env.VITE_ENABLE_WEBSOCKET === 'true',
    pollIntervalMs: Math.max(1000, num(env.VITE_POLL_INTERVAL_MS, 3000)),
    mockStepDelayMs: num(env.VITE_MOCK_STEP_DELAY_MS, 900),
    devAuthUser: env.VITE_DEV_AUTH_USER?.trim() || undefined,
  };
}

/**
 * DEV ONLY. Fetches a signed test token from the gateway's POST /dev/token (enabled only when the
 * gateway runs with APP_ENV=dev) and reuses it until shortly before it expires. The token is kept
 * in memory only: never logged, never written to storage.
 */
export function createDevTokenProvider(baseUrl: string, userId: string, fetchImpl: typeof fetch = (i, init) => fetch(i, init)): TokenProvider {
  let cached: { token: string; expiresAt: number } | undefined;
  let pending: Promise<string> | undefined;
  const base = baseUrl.replace(/\/+$/, '');
  return async () => {
    if (cached && Date.now() < cached.expiresAt) return cached.token;
    pending ??= (async () => {
      try {
        let response: Response;
        try {
          response = await fetchImpl(`${base}/dev/token`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
            body: JSON.stringify({ user_id: userId }),
          });
        } catch {
          throw new ApiError('network', 'Could not reach the gateway to get a development token');
        }
        const body: unknown = await response.json().catch(() => undefined);
        if (!response.ok) throw errorFromStatus(response.status, body);
        const b = body as { access_token?: unknown; expires_in?: unknown };
        if (typeof b.access_token !== 'string') throw new ApiError('contract', 'Token response had no access_token');
        const ttl = typeof b.expires_in === 'number' ? b.expires_in : 3600;
        cached = { token: b.access_token, expiresAt: Date.now() + Math.max(0, ttl - 60) * 1000 };
        return b.access_token;
      } finally {
        pending = undefined;
      }
    })();
    return pending;
  };
}

export function createTransport(config: AppConfig): Transport {
  if (config.transportMode === 'http') {
    return createHttpTransport({
      baseUrl: config.apiBaseUrl,
      enableWebSocket: config.enableWebSocket,
      // A cold Gemma plan can take about a minute. The gateway planner limit for this demo is 90s.
      timeoutMs: 120_000,
      ...(config.devAuthUser ? { getToken: createDevTokenProvider(config.apiBaseUrl, config.devAuthUser) } : {}),
    });
  }
  return createMockTransport({ stepDelayMs: config.mockStepDelayMs, latencyMs: Math.min(250, config.mockStepDelayMs) });
}
