export interface DemoRequestContext {
  method: string;
  path: string;
  searchParams: URLSearchParams;
  rawUrl: string;
  headers: Record<string, string>;
  bodyText: string;
  bodyBytesLength: number;
  bodyJson: <T = Record<string, unknown>>() => T;
  signal?: AbortSignal;
}

export interface DemoEndpointHandler {
  reset(): void;
  handle(req: DemoRequestContext): Response | Promise<Response>;
}

export function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'Content-Type': 'application/json; charset=utf-8' },
  });
}

export function errorResponse(error: string, status = 400, extra?: Record<string, unknown>): Response {
  return jsonResponse({ ok: false, error, ...extra }, status);
}

export function svgResponse(svg: string, status = 200): Response {
  return new Response(svg, {
    status,
    headers: { 'Content-Type': 'image/svg+xml; charset=utf-8' },
  });
}

export function parseJsonSafe<T = Record<string, unknown>>(raw: string): T {
  if (!raw || !raw.trim()) {
    return {} as T;
  }
  try {
    return JSON.parse(raw) as T;
  } catch {
    return {} as T;
  }
}

export function delayWithAbort(ms: number, signal?: AbortSignal): Promise<'elapsed' | 'aborted'> {
  return new Promise((resolve) => {
    if (signal?.aborted) {
      resolve('aborted');
      return;
    }
    const onAbort = () => {
      clearTimeout(timer);
      resolve('aborted');
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve('elapsed');
    }, ms);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}
