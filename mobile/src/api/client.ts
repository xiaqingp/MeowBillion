import { fetchJsonWithTimeout, RequestTimeoutError } from './connection';

type FetchImplementation = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;

export class ApiError extends Error {
  constructor(
    message: string,
    public readonly status: number,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

type ApiClientOptions = {
  baseUrl: string;
  getToken: () => Promise<string | null>;
  fetchImpl?: FetchImplementation;
  onUnauthorized?: () => void | Promise<void>;
};

export type GetRequestOptions = {
  retry?: boolean;
  dashboardLoadId?: string;
};

export function createTraceId(): string {
  return Math.random().toString(16).slice(2, 10).padEnd(8, '0');
}

export function createApiClient({ baseUrl, getToken, fetchImpl = fetch, onUnauthorized }: ApiClientOptions) {
  async function request<T>(
    path: string,
    init: RequestInit = {},
    timeoutMs?: number,
    trace?: { requestId: string; attempt: number; dashboardLoadId?: string },
  ): Promise<T> {
    const token = await getToken();
    const headers = new Headers(init.headers);
    headers.set('Accept', 'application/json');
    if (token) {
      headers.set('Authorization', `Bearer ${token}`);
    }
    if (trace) {
      headers.set('X-Request-Id', trace.requestId);
      headers.set('X-Request-Attempt', String(trace.attempt));
      if (trace.dashboardLoadId) {
        headers.set('X-Dashboard-Load-Id', trace.dashboardLoadId);
      }
    }
    if (init.body && !headers.has('Content-Type')) {
      headers.set('Content-Type', 'application/json');
    }

    const { response, payload } = await fetchJsonWithTimeout<T | null>(`${baseUrl}${path}`, { ...init, headers }, fetchImpl, timeoutMs);
    if (!response.ok) {
      if (response.status === 401) await onUnauthorized?.();
      throw new ApiError((payload as { error?: string } | null)?.error || `Request failed (${response.status})`, response.status);
    }
    return payload as T;
  }

  async function get<T>(path: string, { retry = false, dashboardLoadId }: GetRequestOptions = {}): Promise<T> {
    const requestId = createTraceId();
    try {
      return await request<T>(path, {}, undefined, { requestId, attempt: 1, dashboardLoadId });
    } catch (error) {
      const transient = error instanceof RequestTimeoutError
        || (error instanceof TypeError && /network request failed|failed to fetch/i.test(error.message))
        || (error instanceof ApiError && [502, 503, 504].includes(error.status));
      if (!retry || !transient) throw error;
      return request<T>(path, {}, undefined, { requestId, attempt: 2, dashboardLoadId });
    }
  }

  return {
    get,
    post: <T>(path: string, body?: unknown, { timeoutMs }: { timeoutMs?: number } = {}) => request<T>(path, {
      method: 'POST',
      body: body === undefined ? undefined : JSON.stringify(body),
    }, timeoutMs, { requestId: createTraceId(), attempt: 1 }),
    patch: <T>(path: string, body?: unknown) => request<T>(path, {
      method: 'PATCH',
      body: body === undefined ? undefined : JSON.stringify(body),
    }, undefined, { requestId: createTraceId(), attempt: 1 }),
    delete: <T>(path: string) => request<T>(path, { method: 'DELETE' }, undefined, { requestId: createTraceId(), attempt: 1 }),
  };
}
