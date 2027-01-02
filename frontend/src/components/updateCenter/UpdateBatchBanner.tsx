import { formatVersionTransition } from '../../lib/autoUpdateState';
import {
  computeBatchOverallPercent,
  type BatchItemStatus,
  type UpdateCenterSnapshot,
} from '../../lib/updateCenterState';
import { HyperGlassIcon } from '../HyperGlassIcon';
import { ProgressBar } from '../ProgressBar';

const BATCH_STATUS_LABELS: Record<BatchItemStatus, string> = {
  queued: '排队中',
  running: '更新中',
  waiting_restart: '等待重启',
  succeeded: '已完成',
  failed: '失败',
  skipped: '已跳过',
  cancelled: '已取消',
  interrupted: '已中断',
};

export interface UpdateBatchBannerProps {
  batch: UpdateCenterSnapshot['batch'] | null;
  activeBatch: boolean;
  batchBusy: boolean;
  reconnectingHub: boolean;
  isFocusedBatchVerifying: boolean;
  isFocusedBatchUnverified: boolean;
  isFocusedBatchStale: boolean;
  retryableTargets: string[];
  onRetryVerifyFocusedBatch?: () => void;
  onClearFocusedBatch?: () => void;
  onTriggerBatch: (targets: string[]) => void;
}

export function UpdateBatchBanner({
  batch,
  activeBatch,
  batchBusy,
  reconnectingHub,
  isFocusedBatchVerifying,
  isFocusedBatchUnverified,
  isFocusedBatchStale,
  retryableTargets,
  onRetryVerifyFocusedBatch,
  onClearFocusedBatch,
  onTriggerBatch,
}: UpdateBatchBannerProps) {
  if (isFocusedBatchVerifying) {
    return (
      <div
        className="hg-uc-batch-banner"
        role="status"
        data-testid="hg-uc-focus-batch-checking"
      >
        <div className="hg-uc-batch-head">
          <span className="hg-uc-batch-head-left">
            <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
            <span>正在核对通知对应的更新批次状态…</span>
          </span>
        </div>
      </div>
    );
  }

  if (isFocusedBatchUnverified) {
    return (
      <div
        className="hg-uc-stale-batch-card"
        role="status"
        data-testid="hg-uc-unverified-batch-notice"
      >
        <div className="hg-uc-stale-batch-head">
          <HyperGlassIcon name="alert-triangle" size={15} />
          <span>无法核对通知对应的批量更新状态</span>
        </div>
        <div>
          当前无法读取最新更新状态，为避免误操作过期批次，已禁用从此通知直接重试。请重新读取状态，或转到当前更新中心查看。
        </div>
        {(onRetryVerifyFocusedBatch || onClearFocusedBatch) && (
          <div className="hg-uc-stale-batch-actions">
            {onRetryVerifyFocusedBatch && (
              <button
                type="button"
                className="hg-btn hg-btn-primary hg-btn-sm"
                data-testid="hg-uc-retry-verify-batch-btn"
                onClick={onRetryVerifyFocusedBatch}
              >
                重新读取
              </button>
            )}
            {onClearFocusedBatch && (
              <button
                type="button"
                className="hg-btn hg-btn-glass hg-btn-sm"
                data-testid="hg-uc-view-current-update-center-btn"
                onClick={onClearFocusedBatch}
              >
                转到当前更新中心
              </button>
            )}
          </div>
        )}
      </div>
    );
  }

  if (isFocusedBatchStale) {
    return (
      <div
        className="hg-uc-stale-batch-card"
        role="status"
        data-testid="hg-uc-stale-batch-notice"
      >
        <div className="hg-uc-stale-batch-head">
          <HyperGlassIcon name="alert-triangle" size={15} />
          <span>该通知对应的批量更新已过期</span>
        </div>
        <div>
          {batch
            ? '当前更新中心已记录更新的批量任务，为避免误操作其他批次，无法直接从此通知重试原批次失败项。'
            : '原批量更新记录已不存在，无法直接从此通知重试原批次失败项。'}
        </div>
        {onClearFocusedBatch && (
          <div className="hg-uc-stale-batch-actions">
            <button
              type="button"
              className="hg-btn hg-btn-glass hg-btn-sm"
              data-testid="hg-uc-view-current-update-center-btn"
              onClick={onClearFocusedBatch}
            >
              查看更新中心
            </button>
          </div>
        )}
      </div>
    );
  }

  const batchProgress = batch ? computeBatchOverallPercent(batch) : null;
  if (!batch || !batchProgress) {
    return null;
  }

  const batchFailureErrors =
    batch.status === 'failed'
      ? batch.items
          .filter(
            (item) =>
              (item.status === 'failed' || item.status === 'interrupted') &&
              Boolean(item.error),
          )
          .map((item) => `${item.name}：${item.error}`)
      : [];
  const batchFailureAlertText =
    batch.status === 'failed'
      ? batchFailureErrors.length > 0
        ? `批量更新未全部完成（${batchProgress.doneCount}/${batchProgress.totalCount}）：${batchFailureErrors.join('；')}`
        : `批量更新未全部完成（${batchProgress.doneCount}/${batchProgress.totalCount}）`
      : '';

  return (
    <div
      className={`hg-uc-batch-banner ${activeBatch ? 'is-active' : ''} ${batch.status === 'failed' ? 'is-failed' : ''}`}
      data-testid="hg-uc-batch-banner"
    >
      {batch.status === 'failed' ? (
        <>
          <div
            className="hg-sr-only"
            role="alert"
            aria-atomic="true"
            data-testid="hg-uc-batch-alert"
          >
            {batchFailureAlertText}
          </div>
          <div key="batch-head-failed" className="hg-uc-batch-head">
            <span className="hg-uc-batch-head-left">
              <HyperGlassIcon name="alert-triangle" size={15} />
              <span>批量更新未全部完成</span>
            </span>
            <span className="tabular-nums">
              {batchProgress.doneCount}/{batchProgress.totalCount}
            </span>
          </div>
        </>
      ) : (
        <div
          key="batch-head-status"
          className="hg-uc-batch-head"
          role="status"
          aria-atomic="true"
        >
          <span className="hg-uc-batch-head-left">
            {activeBatch ? (
              <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
            ) : (
              <HyperGlassIcon name="check-circle" size={15} />
            )}
            <span>
              {batch.status === 'waiting_hub_restart'
                ? '正在升级 Hub 本体并等待重启续跑'
                : batch.status === 'running'
                  ? '批量更新执行中'
                  : batch.status === 'cancelled'
                    ? '批量更新已取消'
                    : '最近一次批量更新已完成'}
            </span>
          </span>
          <span className="tabular-nums">
            {batchProgress.doneCount}/{batchProgress.totalCount}
          </span>
        </div>
      )}

      {batchProgress.mode === 'determinate' ? (
        <ProgressBar
          ariaLabel="批量更新总进度"
          model={{
            kind: 'task',
            fillPercent: batchProgress.percent,
            tone: batch.status === 'failed' ? 'danger' : batch.status === 'completed' ? 'ok' : 'primary',
            valueLabel: `${batchProgress.percent}%`,
            statusLabel: null,
            captionLabel: null,
          }}
        />
      ) : (
        <div className="hg-op-indeterminate-track" role="progressbar" aria-label="批量更新等待中">
          <div className="hg-op-indeterminate-bar" />
        </div>
      )}

      {batch.status === 'waiting_hub_restart' && (
        <div className="hg-uc-batch-note">
          Hub 升级完成重启后会自动接力更新剩余插件，可放心关闭此窗口。
        </div>
      )}

      <ul className="hg-uc-batch-items">
        {batch.items.map((item) => {
          const showItemError =
            (item.status === 'failed' || item.status === 'interrupted') &&
            Boolean(item.error);
          return (
            <li
              key={item.targetKey}
              className={`hg-uc-batch-item${showItemError ? ' has-error' : ''}`}
            >
              <div className="hg-uc-batch-item-main">
                <span className="hg-uc-batch-item-name">
                  <span>{item.name}</span>
                  <small className="tabular-nums">
                    {formatVersionTransition(item.fromVersion, item.toVersion)}
                  </small>
                </span>
                <span className={`hg-uc-batch-item-status is-${item.status} tabular-nums`}>
                  {item.status === 'running' && item.percent != null
                    ? `${item.stage || '更新中'} ${Math.round(item.percent)}%`
                    : item.stage || BATCH_STATUS_LABELS[item.status]}
                </span>
              </div>
              {showItemError && (
                <div
                  className="hg-uc-batch-item-error"
                  data-testid={`hg-uc-batch-error-${item.targetKey}`}
                >
                  {item.error}
                </div>
              )}
            </li>
          );
        })}
      </ul>

      {!activeBatch && retryableTargets.length > 0 && (
        <div className="hg-uc-batch-actions">
          <button
            type="button"
            className="hg-btn hg-btn-primary hg-btn-sm"
            data-testid="hg-uc-retry-failed-btn"
            disabled={batchBusy || reconnectingHub}
            onClick={() => onTriggerBatch(retryableTargets)}
          >
            <HyperGlassIcon
              name={batchBusy ? 'spinner' : 'refresh'}
              size={14}
              className={batchBusy ? 'hg-spin' : undefined}
            />
            <span>
              {retryableTargets.length > 1
                ? `重试失败项（${retryableTargets.length}）`
                : '重试失败项'}
            </span>
          </button>
        </div>
      )}
    </div>
  );
}
