import type { NvrPreparation } from './nvrState';
import { workbenchApiGet, workbenchApiPost, type WorkbenchRuntimeContext } from '../../../../frontend/src/lib/workbenchClient';

const PREPARATION_POLL_DELAYS_MS = [200, 350, 500, 1000] as const;

export function preparationPollDelayMs(attempt: number): number {
  const index = Math.max(0, Math.floor(Number.isFinite(attempt) ? attempt : 0));
  return PREPARATION_POLL_DELAYS_MS[Math.min(index, PREPARATION_POLL_DELAYS_MS.length - 1)];
}

function pause(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) { reject(new DOMException('Cancelled', 'AbortError')); return; }
    const abort = () => { clearTimeout(timer); reject(new DOMException('Cancelled', 'AbortError')); };
    const timer = setTimeout(() => { signal.removeEventListener('abort', abort); resolve(); }, ms);
    signal.addEventListener('abort', abort, { once: true });
  });
}

/** A preparation is ready only when all resources of its finite range are published. */
export async function prepareNvrRange(
  ctx: WorkbenchRuntimeContext,
  kind: 'playback' | 'export',
  body: { cameraId: string; from: string; to: string; continuous?: boolean },
  signal: AbortSignal,
  onProgress?: (job: NvrPreparation) => void,
): Promise<NvrPreparation> {
  let jobId: string | null = null;
  let ready = false;
  try {
    if (signal.aborted) throw new DOMException('Cancelled', 'AbortError');
    // Once submitted, receive the subscription id even if the view is closed
    // in the meantime. The finally block can then release that subscription.
    let result = await workbenchApiPost<NvrPreparation>(ctx, `/api/recordings/prepare-${kind}`, body,
      { timeoutMs: 15000 });
    jobId = result.data?.jobId ?? null;
    const deadline = Date.now() + 600_000;
    let pollAttempt = 0;
    while (!signal.aborted) {
      if (!result.ok || !result.data) throw new Error(result.error || '准备录像失败');
      const job = result.data;
      jobId = job.jobId;
      onProgress?.(job);
      if (job.state === 'ready') { ready = true; return job; }
      if (job.state === 'failed' || job.state === 'cancelled') throw new Error(job.error?.message || '录像准备已停止');
      if (!jobId || Date.now() >= deadline) throw new Error('准备录像超时，请缩小范围后重试');
      await pause(preparationPollDelayMs(pollAttempt++), signal);
      result = await workbenchApiGet<NvrPreparation>(ctx, `/api/recordings/preparations/${encodeURIComponent(jobId)}`,
        { signal, timeoutMs: 15000 });
    }
    throw new DOMException('Cancelled', 'AbortError');
  } finally {
    if (jobId && !ready) {
      void workbenchApiPost(ctx, '/api/recordings/cancel-preparation', { jobId }, { timeoutMs: 5000 });
    }
  }
}
