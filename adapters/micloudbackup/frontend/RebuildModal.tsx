import { useEffect, useRef, useState } from 'react';
import { HyperGlassCheckbox } from '../../../frontend/src/components/HyperGlassCheckbox';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import { mcbPost, MiCloudApiError } from './client';

interface Props {
  draft: Readonly<Record<string, unknown>>;
  privateDir?: string;
  accountLabel: string;
  onClose: () => void;
  onSubmitted: (created: boolean) => void;
}

/** Confirm task creation only; enumeration and file verification run in the task queue. */
export function RebuildModal({ draft, privateDir, accountLabel, onClose, onSubmitted }: Props) {
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [uncertain, setUncertain] = useState(false);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);

  const start = async () => {
    if (!confirmed || request.current || uncertain) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError('');
    try {
      const result = await mcbPost<{ taskId?: string; queued?: boolean }>('tasks/rebuild/start', draft, controller.signal);
      if (controller.signal.aborted) return;
      if (!result.taskId || result.queued !== true) {
        setUncertain(true);
        setError('服务端未确认任务已创建并排队，请返回任务列表核对，不要重复提交。');
        return;
      }
      onSubmitted(true);
    } catch (e) {
      if (controller.signal.aborted) return;
      if (!(e instanceof MiCloudApiError) || e.status <= 0 || e.status >= 500) {
        setUncertain(true);
        setError('暂未确认任务创建结果，请返回任务列表核对后再重试。');
      } else {
        setError(e.message);
      }
    } finally {
      request.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  };
  const close = uncertain ? () => onSubmitted(false) : onClose;

  return (
    <HyperGlassModal
      isOpen nested modalId="mcb-rebuild-modal"
      title="原位重建备份任务" subtitle="创建任务后，后台核对并继续同步"
      triggerElementId="mcb-task-rebuild-btn" closeDisabled={busy} onClose={close}
      dialogTestId="mcb-rebuild-dialog"
      footer={({ onRequestClose }) => (
        <div className="mcb-modal-footer-actions">
          <button type="button" className="hg-btn" disabled={busy} onClick={onRequestClose}>
            {uncertain ? '返回任务列表' : '返回配置'}
          </button>
          {!uncertain && (
            <button type="button" className="hg-btn hg-btn-primary" disabled={busy || !confirmed}
              onClick={() => void start()} data-testid="mcb-rebuild-confirm">
              {busy ? '正在创建任务…' : '开始重建并同步'}
            </button>
          )}
        </div>
      )}
    >
      <div className="mcb-form-stack">
        <div className="hg-modal-info-box">
          <p>所属账号：{accountLabel}</p>
          <p className="mcb-rebuild-paths">目标目录：{String(draft.targetDir ?? '')}</p>
          {privateDir ? <p className="mcb-rebuild-paths">私密目录：{privateDir}</p> : null}
          <ul>
            <li>一致文件核验后直接入库，无需重新下载。</li>
            <li>本地缺失的云端文件直接补拉。</li>
            <li>重名但内容不一致的文件原样保留，进入失败项列表等待处理。</li>
            <li>仅本地存在的文件原样保留，重建结束后生成路径清单（如有）。</li>
          </ul>
        </div>
        {error && <div className="hg-modal-danger-box" role="alert">{error}</div>}
        <HyperGlassCheckbox checked={confirmed} disabled={busy || uncertain} onChange={setConfirmed}
          label="我已核对账号、目录，并确认创建任务后在后台重建与同步"
          testId="mcb-rebuild-explicit-confirm" />
      </div>
    </HyperGlassModal>
  );
}
