/** Minimal JSON HTTP client that maps every failure to a typed ApiError. */
import { ApiError, errorFromStatus } from './errors';

/** Returns a bearer token, or null to send none (gateway AUTH_MODE=optional). */
export type TokenProvider = () => Promise<string | null>;

export interface ClientOptions {
  baseUrl: string; // '' = same origin (Vite dev proxy)
  timeoutMs?: number;
  fetchImpl?: typeof fetch;
  getToken?: TokenProvider;
}

export interface RequestOptions {
  /** Non-2xx statuses whose JSON body is still a valid answer (e.g. 503 from /health/ready). */
  acceptStatuses?: number[];
}

export class JsonClient {
  private readonly baseUrl: string;
  private readonly timeoutMs: number;
  private readonly fetchImpl: typeof fetch;
  private readonly getToken: TokenProvider | undefined;

  constructor(options: ClientOptions) {
    this.baseUrl = options.baseUrl.replace(/\/+$/, '');
    this.timeoutMs = options.timeoutMs ?? 10_000;
    this.fetchImpl = options.fetchImpl ?? ((input, init) => fetch(input, init));
    this.getToken = options.getToken;
  }

  get<T>(path: string, options?: RequestOptions): Promise<T> {
    return this.request<T>('GET', path, undefined, options);
  }

  post<T>(path: string, body: unknown, options?: RequestOptions): Promise<T> {
    return this.request<T>('POST', path, body, options);
  }

  private async request<T>(method: string, path: string, body?: unknown, options?: RequestOptions): Promise<T> {
    const headers: Record<string, string> = { Accept: 'application/json' };
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    const token = this.getToken ? await this.getToken() : null;
    if (token) headers.Authorization = `Bearer ${token}`;

    const controller = new AbortController();
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, this.timeoutMs);
    let response: Response;
    try {
      const init: RequestInit = { method, headers, signal: controller.signal };
      if (body !== undefined) init.body = JSON.stringify(body);
      response = await this.fetchImpl(`${this.baseUrl}${path}`, init);
    } catch {
      throw timedOut
        ? new ApiError('timeout', `No response after ${Math.round(this.timeoutMs / 1000)} seconds`)
        : new ApiError('network', 'Network request failed');
    } finally {
      clearTimeout(timer);
    }
    let parsed: unknown = undefined;
    const text = await response.text();
    if (text) {
      try {
        parsed = JSON.parse(text);
      } catch {
        if (response.ok) throw new ApiError('contract', 'Response was not JSON', response.status);
      }
    }
    if (!response.ok && !options?.acceptStatuses?.includes(response.status)) throw errorFromStatus(response.status, parsed);
    return parsed as T;
  }
}
