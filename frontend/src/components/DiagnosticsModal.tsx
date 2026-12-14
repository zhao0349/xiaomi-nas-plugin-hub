import React, { useMemo } from 'react';
import {
  DIAGNOSTICS_WINDOW_OPTIONS,
  formatDiagnosticsBytes,
  summarizeDiagnosticsReport,
  type DiagnosticsSnapshot,
} from '../lib/diagnosticsClient';
import { HyperGlassCheckbox } from './HyperGlassCheckbox';
import { HyperGlassIcon } from './HyperGlassIcon';

const DEFAULT_REVIEW_NOTICE =
  '本诊断快照按允许字段白名单实时生成（默认不包含日志），严禁采集密码、Token、Cookie、私钥、软件源 PEM 公钥或 /nas/pool0 用户业务文件。文件仅保存在当前设备本地；弹窗预览与「复制内容」使用 512 KiB 动态分配摘要，点击「下载诊断文件」将导出当前条件下的完整脱敏日志，公开分享前请先预览并复核。';

const UPDATE_STATUS_LABELS: Record<string, string> = {
  idle: '未发现更新',
  up_to_date: '已是最新',
  available: '有可用更新',
  installing: '正在更新',
  succeeded: '已更新待重启',
  failed: '更新失败',
  no_release: '未找到发行版',
};

export interface DiagnosticsModalProps {
  includeLogs: boolean;
  windowMinutes: number;
  loading: boolean;
  error: string | null;
  downloadNotice?: { tone: 'info' | 'error'; text: string } | null;
  snapshot: DiagnosticsSnapshot | null;
  onToggleIncludeLogs: (next: boolean) => void;
  onChangeWindowMinutes: (next: number) => void;
  onRefresh: () => void;
}

export const DiagnosticsModal: React.FC<DiagnosticsModalProps> = ({
  includeLogs,
  windowMinutes,
  loading,
  error,
  downloadNotice,
  snapshot,
  onToggleIncludeLogs,
  onChangeWindowMinutes,
  onRefresh,
}) => {
  const report = snapshot?.report;
  const summary = useMemo(
    () => (report ? summarizeDiagnosticsReport(report) : null),
    [report],
  );

  const updateLabel = summary
    ? summary.hubUpdateStatus === 'available' && summary.hubUpdateLatestVersion
      ? `可升级至 v${summary.hubUpdateLatestVersion}`
      : UPDATE_STATUS_LABELS[summary.hubUpdateStatus] || summary.hubUpdateStatus
    : '';

  return (
    <div className="hg-diagnostics-wrap" data-testid="hg-diagnostics-modal">
      <div className="hg-modal-info-box" style={{ padding: '10px 12px', fontSize: 12.5 }}>
        {report?.reviewNotice || DEFAULT_REVIEW_NOTICE}
      </div>

      <div className="hg-diagnostics-controls">
        <div className="hg-diagnostics-controls-main">
          <HyperGlassCheckbox
            id="hg-diag-include-logs"
            className="hg-diagnostics-toggle"
            checked={includeLogs}
            disabled={loading}
            onChange={onToggleIncludeLogs}
            label="附带受管服务最近日志、本次开机恢复日志及跨重启关键日志（默认关闭，导出前严格脱敏）"
          />
          <div className="hg-diagnostics-window-row">
            <span className="hg-diagnostics-window-label">日志回溯窗口</span>
            <div
              className="hg-diagnostics-window-group"
              role="radiogroup"
              aria-label="日志回溯窗口"
            >
              {DIAGNOSTICS_WINDOW_OPTIONS.map((optMinutes) => {
                const selected = windowMinutes === optMinutes;
                const disabled = !includeLogs || loading;
                return (
                  <button
                    key={optMinutes}
                    type="button"
                    role="radio"
                    aria-checked={selected}
                    disabled={disabled}
                    data-testid={`hg-diag-window-${optMinutes}`}
                    className={`hg-diag-window-btn${selected ? ' is-selected' : ''}`}
                    onClick={() => onChangeWindowMinutes(optMinutes)}
                  >
                    {optMinutes} 分钟
                  </button>
                );
              })}
            </div>
            {!includeLogs && (
              <span className="hg-diagnostics-window-hint">勾选日志后生效（恢复日志始终查本次开机）</span>
            )}
          </div>
        </div>
        <button
          type="button"
          className="hg-btn hg-btn-glass hg-btn-sm"
          disabled={loading}
          onClick={onRefresh}
        >
          <HyperGlassIcon
            name={loading ? 'spinner' : 'refresh'}
            size={14}
            className={loading ? 'hg-spin' : ''}
          />
          <span>{loading ? '生成中…' : '重新生成'}</span>
        </button>
      </div>

      {error && (
        <div className="hg-modal-danger-box" role="alert">
          {error}
        </div>
      )}

      {downloadNotice && (
        <div
          className={downloadNotice.tone === 'error' ? 'hg-modal-danger-box' : 'hg-modal-info-box'}
          role={downloadNotice.tone === 'error' ? 'alert' : 'status'}
          data-testid="hg-diagnostics-download-notice"
        >
          {downloadNotice.text}
        </div>
      )}

      {loading && !snapshot ? (
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '12px 0' }}>
          <HyperGlassIcon name="spinner" size={18} className="hg-spin" />
          <span>正在按白名单采集只读诊断信息…</span>
        </div>
      ) : snapshot && report && summary ? (
        <>
          <section
            className={`hg-diag-summary is-${summary.overallTone}`}
            data-testid="hg-diagnostics-summary"
          >
            <div className="hg-diag-summary-head">
              <div className="hg-diag-summary-status">
                <HyperGlassIcon
                  name={summary.overallTone === 'ok' ? 'check-circle' : 'alert-triangle'}
                  size={16}
                />
                <strong>
                  {summary.issueCount > 0
                    ? `检测到 ${summary.issueCount} 项异常或告警`
                    : summary.overallTone === 'warn'
                      ? '部分采集项已降级或裁剪'
                      : '核心服务与近期任务未见异常'}
                </strong>
              </div>
              <div className="hg-diag-summary-badges tabular-nums">
                <span className="hg-diag-badge">Hub v{summary.hubVersion}</span>
                {summary.developerModeEnabled && (
                  <span className="hg-diag-badge is-warn">开发者模式已开启</span>
                )}
              </div>
            </div>

            <div className="hg-diag-metrics tabular-nums">
              <div className="hg-diag-metric-card">
                <span className="hg-diag-metric-label">Hub 自更新</span>
                <strong className="hg-diag-metric-val">{updateLabel}</strong>
              </div>
              <div className="hg-diag-metric-card">
                <span className="hg-diag-metric-label">宿主概览</span>
                <strong className="hg-diag-metric-val">
                  {summary.hostArch}
                  {summary.hostUptimeText ? ` · 运行 ${summary.hostUptimeText}` : ''}
                </strong>
                {(summary.memorySummaryText || summary.dataDiskFreeText) && (
                  <span className="hg-diag-metric-sub">
                    {[
                      summary.memorySummaryText ? `内存 ${summary.memorySummaryText}` : null,
                      summary.dataDiskFreeText ? `/data ${summary.dataDiskFreeText}` : null,
                      summary.tmpDiskFreeText ? `/tmp ${summary.tmpDiskFreeText}` : null,
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  </span>
                )}
              </div>
              <div className="hg-diag-metric-card">
                <span className="hg-diag-metric-label">受管插件</span>
                <strong className="hg-diag-metric-val">
                  已安装 {summary.installedPluginCount} / {summary.totalPluginCount}
                </strong>
                <span className="hg-diag-metric-sub">
                  {summary.unhealthyPluginCount > 0
                    ? `异常插件 ${summary.unhealthyPluginCount} 个`
                    : '受管插件运行健康'}
                </span>
              </div>
              <div className="hg-diag-metric-card">
                <span className="hg-diag-metric-label">软件源与存储池</span>
                <strong className="hg-diag-metric-val">
                  已启用 {summary.enabledSourceCount} 个源
                </strong>
                <span className="hg-diag-metric-sub">
                  {summary.pool0Mounted === null
                    ? '存储池状态离线未探测'
                    : summary.pool0Mounted
                      ? '/nas/pool0 已挂载'
                      : '/nas/pool0 未挂载'}
                </span>
              </div>
            </div>

            {summary.highlights.length > 0 && (
              <ul className="hg-diag-highlights">
                {summary.highlights.map((item, idx) => (
                  <li key={`${item.category}-${item.title}-${idx}`} className={`hg-diag-highlight is-${item.tone}`}>
                    <span className="hg-diag-highlight-tag">{item.category}</span>
                    <div className="hg-diag-highlight-body">
                      <strong>{item.title}</strong>
                      <span>{item.detail}</span>
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </section>

          <div className="hg-diagnostics-meta tabular-nums">
            <span>Schema v{report.schemaVersion}</span>
            <span>预览体积 {formatDiagnosticsBytes(snapshot.bytes)} / 512 KiB（下载导出完整版）</span>
            <span>
              状态：
              {Object.entries(report.sectionStatus)
                .map(([k, v]) => `${k}=${v}`)
                .join(' · ')}
            </span>
            {report.truncated && (
              <span style={{ color: 'var(--status-warn-text)', fontWeight: 600 }}>
                已按安全上限裁剪：{report.truncationReasons.join(', ')}
              </span>
            )}
          </div>
          <pre
            className="hg-diagnostics-preview"
            data-testid="hg-diagnostics-preview"
          >
            {snapshot.text}
          </pre>
        </>
      ) : null}
    </div>
  );
};
