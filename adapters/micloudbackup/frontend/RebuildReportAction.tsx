import { useEffect, useRef, useState } from 'react';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import { HyperGlassTextarea } from '../../../frontend/src/components/HyperGlassTextarea';
import { useToast } from '../../../frontend/src/components/NotificationCenterProvider';
import { copyTextToClipboard } from '../../../frontend/src/lib/clipboard';
import { triggerBrowserBlobDownload } from '../../../frontend/src/lib/nasDownload';
import { detectFrontendHostChannel } from '../../../frontend/src/lib/navigation';
import { mcbFetchRebuildReport } from './client';
import type { MiCloudRunRecord } from './types';

const previewBytes = 256 * 1024;
async function readPreview(response: Response) {
  const reader = response.body?.getReader?.();
  if (!reader) throw new Error('此客户端无法预览清单，请按显示的路径查看完整文件。');
  const data = new Uint8Array(previewBytes);
  let used = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) return { text: new TextDecoder().decode(data.subarray(0, used)), truncated: false };
      const remaining = data.length - used;
      data.set(value.subarray(0, remaining), used);
      if (value.length > remaining) {
        void reader.cancel().catch(() => {});
        // Paths can contain multibyte characters. Never display/copy a partial last line.
        return { text: new TextDecoder().decode(data.subarray(0, data.lastIndexOf(10) + 1)), truncated: true };
      }
      used += value.length;
    }
  } finally { reader.releaseLock(); }
}

export function useRebuildReport(historyOpen: boolean) {
  const preview = detectFrontendHostChannel() !== 'lan_browser';
  const toast = useToast();
  const field = useRef<HTMLTextAreaElement>(null);
  const request = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState('');
  const [report, setReport] = useState<{ text: string; truncated: boolean; path: string; triggerId: string } | null>(null);
  const [copyStatus, setCopyStatus] = useState('');
  useEffect(() => {
    if (!historyOpen) { setReport(null); setBusy(''); }
    return () => { request.current?.abort(); request.current = null; };
  }, [historyOpen]);

  async function open(run: MiCloudRunRecord, path: string, triggerId: string) {
    if (request.current) return;
    const ctrl = new AbortController();
    request.current = ctrl;
    setBusy(run.runId);
    const timer = window.setTimeout(() => ctrl.abort(), 30000);
    try {
      const response = await mcbFetchRebuildReport(run.taskId, run.runId, ctrl.signal);
      if (preview) {
        const result = await readPreview(response);
        if (!ctrl.signal.aborted) { setReport({ ...result, path, triggerId }); setCopyStatus(''); }
      } else {
        window.clearTimeout(timer); // A full LAN download has no preview size/time limit.
        const blob = await response.blob();
        if (ctrl.signal.aborted) return;
        if (!triggerBrowserBlobDownload(blob, path.split('/').pop() || 'rebuild-local-only.txt')) {
          throw new Error('未能触发浏览器下载，请按显示的路径查看清单。');
        }
        toast('已请求浏览器下载清单，请在下载列表确认。');
      }
    } catch (error) {
      if (request.current === ctrl) toast(ctrl.signal.aborted ? '读取清单超时，请重试或按显示的路径查看。'
        : error instanceof Error ? error.message : '读取清单失败');
    } finally {
      window.clearTimeout(timer);
      if (request.current === ctrl) { request.current = null; setBusy(''); }
    }
  }

  async function copy() {
    if (!report) return;
    const copied = await copyTextToClipboard(report.text, { focusAnchor: field.current });
    if (copied) {
      setCopyStatus(report.truncated ? '已复制预览中的路径。' : '清单已复制。');
    } else {
      field.current?.focus();
      field.current?.select();
      setCopyStatus('已选中显示的路径，请使用系统复制。');
    }
  }

  function renderRebuildReport(run: MiCloudRunRecord) {
    const path = run.localOnlyReportPath;
    const id = `mcb-rebuild-report-${run.runId}`;
    return path ? <div className="mcb-rebuild-report">
      <span>仅本地存在文件清单：{path}</span>
      <button id={id} data-testid={id} type="button" className="hg-btn hg-btn-sm"
        disabled={Boolean(busy)} onClick={() => void open(run, path, id)}>
        {busy === run.runId ? '正在读取…' : preview ? '查看清单' : '下载清单'}
      </button>
    </div> : null;
  }
  const reportModal = report && <HyperGlassModal isOpen modalId="mcb-rebuild-report-modal" title="仅本地存在文件清单"
    triggerElementId={report.triggerId} onClose={() => setReport(null)}
    footer={<button type="button" className="hg-btn" disabled={!report.text} onClick={() => void copy()}>
      {report.truncated ? '复制已显示路径' : '复制清单'}</button>}>
    {report.truncated && <p>清单超过 256 KiB，仅预览开头的完整路径。完整清单请查看：{report.path}</p>}
    <HyperGlassTextarea ref={field} aria-label="仅本地存在文件路径" readOnly rows={10} value={report.text} />
    {copyStatus && <p role="status">{copyStatus}</p>}
  </HyperGlassModal>;
  return { renderRebuildReport, reportModal };
}
