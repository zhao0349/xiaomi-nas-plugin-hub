import { useEffect, useRef, useState } from 'react';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { HyperGlassTextarea } from '../../components/HyperGlassTextarea';
import { useToast } from '../../components/NotificationCenterProvider';
import { triggerBrowserBlobDownload } from '../../lib/nasDownload';
import { detectFrontendHostChannel } from '../../lib/navigation';
import { mcbFetchRebuildReport } from './client';

export function RebuildReportAction({ taskId, runId, reportPath }: {
  taskId: string; runId: string; reportPath: string;
}) {
  const preview = detectFrontendHostChannel() !== 'lan_browser';
  const toast = useToast();
  const trigger = useRef<HTMLButtonElement>(null);
  const field = useRef<HTMLTextAreaElement>(null);
  const request = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [report, setReport] = useState<string | null>(null);
  const [copyStatus, setCopyStatus] = useState('');
  useEffect(() => () => request.current?.abort(), []);

  async function open() {
    if (request.current) return;
    const ctrl = new AbortController();
    request.current = ctrl;
    setBusy(true);
    try {
      const response = await mcbFetchRebuildReport(taskId, runId, ctrl.signal);
      if (preview) {
        const text = await response.text();
        if (!ctrl.signal.aborted) { setReport(text); setCopyStatus(''); }
      } else {
        const blob = await response.blob();
        if (ctrl.signal.aborted) return;
        if (!triggerBrowserBlobDownload(blob, reportPath.split('/').pop() || 'rebuild-local-only.txt')) {
          throw new Error('未能触发浏览器下载，请按显示的路径查看清单。');
        }
        toast('已请求浏览器下载清单，请在下载列表确认。');
      }
    } catch (error) {
      if (!ctrl.signal.aborted) toast(error instanceof Error ? error.message : '读取清单失败');
    } finally {
      request.current = null;
      if (!ctrl.signal.aborted) setBusy(false);
    }
  }

  async function copy() {
    if (report === null) return;
    try {
      await navigator.clipboard.writeText(report);
      setCopyStatus('清单已复制。');
    } catch {
      field.current?.focus();
      field.current?.select();
      setCopyStatus('已选中清单，请使用系统复制。');
    }
  }

  return <div className="mcb-rebuild-report">
    <span>仅本地存在文件清单：{reportPath}</span>
    <button ref={trigger} type="button" className="hg-btn hg-btn-sm" disabled={busy}
      data-testid={`mcb-rebuild-report-${runId}`} onClick={() => void open()}>
      {busy ? '正在读取…' : preview ? '查看清单' : '下载清单'}
    </button>
    {report !== null && <HyperGlassModal isOpen modalId="mcb-rebuild-report-modal" title="仅本地存在文件清单"
      triggerRef={trigger} onClose={() => setReport(null)}
      footer={<button type="button" className="hg-btn" onClick={() => void copy()}>复制清单</button>}>
      <HyperGlassTextarea ref={field} aria-label="仅本地存在文件路径" readOnly rows={10} value={report} />
      {copyStatus && <p role="status">{copyStatus}</p>}
    </HyperGlassModal>}
  </div>;
}
