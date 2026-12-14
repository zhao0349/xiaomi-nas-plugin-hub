import { deriveImmediateChildDirectories } from '../../../frontend/src/lib/folderBrowserState';
import { validateCreateSubfolderInput } from '../../../frontend/src/lib/pluginWorkbenches';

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

export type DemoCreateSubfolderValidation =
  | { ok: true; nextPath: string }
  | { ok: false; response: Response };

export function validateDemoCreateSubfolder(
  parentPath: string,
  rawName: unknown,
  existingDirectories: readonly string[],
): DemoCreateSubfolderValidation {
  if (typeof rawName !== 'string') {
    return {
      ok: false,
      response: errorResponse('新建子目录名称必须为字符串', 400, {
        errorCode: 'INVALID_SUBFOLDER_NAME',
      }),
    };
  }
  if (!rawName || !rawName.trim()) {
    return {
      ok: false,
      response: errorResponse('新建子目录名称不能为空或仅包含空白字符', 400, {
        errorCode: 'INVALID_SUBFOLDER_NAME',
      }),
    };
  }
  const siblingNames = deriveImmediateChildDirectories(parentPath, existingDirectories).map(
    (child) => child.name,
  );
  const check = validateCreateSubfolderInput(parentPath, rawName, siblingNames);
  if (!check.valid || !check.nextPath) {
    const code = check.code ?? 'INVALID_SUBFOLDER_NAME';
    const status = code === 'SUBFOLDER_CASE_CONFLICT' ? 409 : 400;
    return {
      ok: false,
      response: errorResponse(check.error || '新建子目录名称无效', status, {
        errorCode: code,
      }),
    };
  }
  return { ok: true, nextPath: check.nextPath };
}
