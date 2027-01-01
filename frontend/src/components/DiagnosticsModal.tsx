import React, { useMemo, useState } from 'react';
import {
  DEFAULT_VIEW_FILTERS, DIAGNOSTICS_WINDOW_OPTIONS, formatDiagnosticsBytes, summarizeDiagnosticsReport,
  type DiagnosticsLogLevel, type DiagnosticsQuery, type DiagnosticsReport, type ScopedDiagnosticsSnapshot,
  type LogSettings, type LogSettingsResponse, type LoggingLevel,
} from '../lib/diagnosticsClient';
import type { CatalogPackage } from '../lib/pluginCardState';
import { AdaptivePicker } from './AdaptivePicker';
import { HyperGlassCheckbox } from './HyperGlassCheckbox';
import { HyperGlassNumberInput } from './HyperGlassNumberInput';
import { HyperGlassIcon } from './HyperGlassIcon';

const LEVELS: LoggingLevel[] = ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'];
const RECORD_LEVEL_OPTIONS = LEVELS.map(level => ({ value: level, label: level }));
const VIEW_LEVEL_OPTIONS: Array<{ value: DiagnosticsLogLevel; label: string }> = [
  { value: 'all', label: '全部级别' },
  ...LEVELS.map(level => ({ value: level.toLowerCase() as DiagnosticsLogLevel, label: level })),
  { value: 'unknown', label: '未知级别' },
];
const SCOPE_OPTIONS: Array<{ value: DiagnosticsQuery['scope']; label: string }> = [
  { value: 'overview', label: '系统概况（不含日志）' },
  { value: 'all', label: '全部（含日志）' },
  { value: 'plugins', label: '指定插件（含日志）' },
];

function LogSettingsPanel({ request }: { request: (settings?: LogSettings) => Promise<LogSettingsResponse> }) {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<LogSettingsResponse | null>(null);
  const [draft, setDraft] = useState<LogSettings | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [failed, setFailed] = useState(false);
  async function load(settings?: LogSettings) {
    setBusy(true); setMessage(''); setFailed(false);
    try {
      const response = await request(settings);
      setData(response); setDraft(response.settings);
      if (settings) setMessage('已保存。支持公共日志设置的服务将在后续记录日志时生效，无需重启。');
    } catch (error) {
      setFailed(true); setMessage(error instanceof Error ? error.message : '无法读取日志设置');
    } finally { setBusy(false); }
  }
  const valid = draft && data && Number.isInteger(draft.maxFileMiB)
    && draft.maxFileMiB >= data.limits.minFileMiB && draft.maxFileMiB <= data.limits.maxFileMiB;
  return <div className="hg-diag-settings">
    <button type="button" className="hg-btn hg-btn-glass hg-btn-sm" aria-expanded={open}
      onClick={() => { setOpen(!open); if (!open && !data && !busy) void load(); }}>
      日志记录与保留设置
    </button>
    {open && <div className="hg-diag-settings-body">
      <p>此设置影响使用 Hub 公共日志器的服务。第三方插件及独立日志器可以有自己的设置。设置会保存，重启后仍有效。</p>
      {data && draft && <>
        <div className="hg-diag-field-row">
          <AdaptivePicker label="记录级别" ariaLabel="记录级别" sheetTitle="选择记录级别" variant="dual-line"
            value={draft.level} options={RECORD_LEVEL_OPTIONS} disabled={busy}
            onChange={level => setDraft({ ...draft, level })} />
          <div className="hg-diag-number-setting">
            <label className="hg-picker-label" htmlFor="hg-diag-file-size">单文件容量 (MiB)</label>
            <HyperGlassNumberInput id="hg-diag-file-size" aria-label="单文件容量 (MiB)"
              aria-describedby="hg-diag-file-size-hint" aria-invalid={!valid || undefined}
              required min={data.limits.minFileMiB} max={data.limits.maxFileMiB} step={1}
              value={Number.isFinite(draft.maxFileMiB) ? draft.maxFileMiB : ''} disabled={busy}
              onChange={value => setDraft({ ...draft, maxFileMiB: value.trim() === '' ? NaN : Number(value) })} />
          </div>
        </div>
        <p>默认 {data.defaults.level}。关键日志每服务保留当前文件和上一份，<span id="hg-diag-file-size-hint">单文件 {data.limits.minFileMiB}–{data.limits.maxFileMiB} MiB。</span>
          低于记录级别的事件（包括关键生命周期事件）不会记录。DEBUG 日志只进入易失日志；分享前请检查内容。</p>
        <div className="hg-diag-field-row">
          <button type="button" className="hg-btn hg-btn-glass hg-btn-sm" disabled={busy}
            onClick={() => setDraft(data.defaults)}>恢复默认值</button>
          <button type="button" className="hg-btn hg-btn-primary hg-btn-sm"
            disabled={busy || !valid || (draft.level === data.settings.level && draft.maxFileMiB === data.settings.maxFileMiB)}
            onClick={() => void load(draft)}>保存设置</button>
        </div>
      </>}
      {!data && !busy && <button type="button" className="hg-btn hg-btn-glass hg-btn-sm" onClick={() => void load()}>重试</button>}
      {busy && <span role="status">正在读取或保存设置…</span>}
      {message && <span role={failed ? 'alert' : 'status'}>{message}</span>}
    </div>}
  </div>;
}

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
  query: DiagnosticsQuery;
  packages: CatalogPackage[];
  loading: boolean;
  error: string | null;
  downloadNotice?: { tone: 'info' | 'error'; text: string } | null;
  snapshot: ScopedDiagnosticsSnapshot | null;
  onQueryChange: (query: DiagnosticsQuery, generate?: boolean) => void;
  requestLogSettings: (settings?: LogSettings) => Promise<LogSettingsResponse>;
}

const windowLabel = (minutes: number) => minutes === 0 ? '全部可用' : minutes === 1440 ? '24 小时' : `${minutes} 分钟`;
function localTimeToUTC(value: string): string {
  return value ? new Date(value).toISOString().replace(/\.\d+Z$/, 'Z') : '';
}

export const DiagnosticsModal: React.FC<DiagnosticsModalProps> = ({
  query, packages, loading, error, downloadNotice, snapshot, onQueryChange, requestLogSettings,
}) => {
  const report = snapshot?.report;
  const summary = useMemo(
    () => report && report.scope.kind !== 'plugins' && report.host && report.preflight
      ? summarizeDiagnosticsReport(report as unknown as DiagnosticsReport) : null,
    [report],
  );
  const installed = packages.filter(pkg => pkg.managed && pkg.installedVersion);
  const [keyword, setKeyword] = useState('');
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const changeScope = (scope: DiagnosticsQuery['scope'], pluginIds = scope === 'plugins' ? query.pluginIds : [], generate = true) => {
    setKeyword(''); setFrom(''); setTo('');
    onQueryChange({ ...query, ...DEFAULT_VIEW_FILTERS, scope, pluginIds, windowMinutes: scope === 'overview' ? 60 : query.windowMinutes }, generate);
  };
  const sourceOptions = useMemo(() => [
    { value: '', label: '全部来源' },
    ...(report?.logs.sources ?? []).map(source => ({ value: source.id, label: source.label })),
  ], [report?.logs.sources]);
  const page = report?.pagination;
  const logCount = report?.logs.entries.length || 0;
  const updateLabel = summary
    ? summary.hubUpdateStatus === 'available' && summary.hubUpdateLatestVersion
      ? `可升级至 v${summary.hubUpdateLatestVersion}`
      : UPDATE_STATUS_LABELS[summary.hubUpdateStatus] || summary.hubUpdateStatus
    : '';

  return (
    <div className="hg-diagnostics-wrap" data-testid="hg-diagnostics-modal">
      <div className="hg-modal-info-box" style={{ padding: '10px 12px', fontSize: 12.5 }}>
        {query.scope === 'overview' ? '系统概况不采集日志。' : '日志仅在此设备生成，可能包含插件作者记录的业务信息。'}
        下载 ZIP 按所选范围和回溯窗口重新采集，TXT 和 JSON 来自同一次快照；查看筛选不影响导出。分享前请打开实际文件复核，Hub 不会自动上传。
      </div>
      <div className="hg-diagnostics-controls">
        <div className="hg-diagnostics-controls-main">
          <div className="hg-diag-field-row">
            <AdaptivePicker label="导出范围" ariaLabel="导出范围" sheetTitle="选择导出范围" variant="dual-line"
              value={query.scope} options={SCOPE_OPTIONS} busy={loading}
              onChange={scope => changeScope(scope)} />
          </div>
          {query.scope === 'plugins' && <div className="hg-diag-plugin-list" role="group" aria-label="选择受管插件">
            {installed.length ? installed.map(pkg => <HyperGlassCheckbox key={pkg.id}
              id={`diag-scope-${pkg.id}`} label={pkg.name} checked={query.pluginIds.includes(pkg.id)} disabled={loading}
              onChange={checked => changeScope('plugins', checked
                ? [...query.pluginIds, pkg.id] : query.pluginIds.filter(id => id !== pkg.id), false)} />)
              : <span>没有已安装的受管插件。</span>}
            {query.pluginIds.length === 0 ? <span>请选择至少一个插件。</span> : !snapshot && !loading && <span>已选 {query.pluginIds.length} 个插件，点击生成预览。</span>}
          </div>}
          {query.scope !== 'overview' && <div className="hg-diagnostics-window-row">
            <span className="hg-diagnostics-window-label">采集与导出回溯窗口</span>
            <div className="hg-diagnostics-window-group" role="radiogroup" aria-label="采集与导出回溯窗口" aria-busy={loading}
              onKeyDown={event => {
                const radios = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('button[role=radio]'));
                const current = radios.indexOf(event.target as HTMLButtonElement);
                if (current < 0) return;
                let next: number;
                switch (event.key) {
                  case 'ArrowDown': case 'ArrowRight': next = (current + 1) % radios.length; break;
                  case 'ArrowUp': case 'ArrowLeft': next = (current - 1 + radios.length) % radios.length; break;
                  case 'Home': next = 0; break;
                  case 'End': next = radios.length - 1; break;
                  default: return;
                }
                event.preventDefault();
                event.stopPropagation();
                if (loading) return;
                radios[next].focus({ preventScroll: true });
                radios[next].click();
              }}>
              {DIAGNOSTICS_WINDOW_OPTIONS.map(minutes => <button key={minutes}
                type="button" role="radio" aria-checked={query.windowMinutes === minutes} aria-disabled={loading}
                tabIndex={query.windowMinutes === minutes || (!DIAGNOSTICS_WINDOW_OPTIONS.some(value => value === query.windowMinutes) && minutes === DIAGNOSTICS_WINDOW_OPTIONS[0]) ? 0 : -1}
                data-testid={`hg-diag-window-${minutes}`}
                className={`hg-diag-window-btn${query.windowMinutes === minutes ? ' is-selected' : ''}`}
                onClick={() => { if (!loading) onQueryChange({ ...query, windowMinutes: minutes, page: 1, cursorHistory: [] }); }}>{windowLabel(minutes)}</button>)}
            </div>
            <span className="hg-diagnostics-window-hint">易失日志可能在重启后丢失；持久日志只保留有限文件。同一事件可能出现在两种来源中。全部可用不代表完整历史。</span>
          </div>}
        </div>
        <button type="button" className="hg-btn hg-btn-glass hg-btn-sm" disabled={loading || (query.scope === 'plugins' && !query.pluginIds.length)}
          onClick={() => onQueryChange({ ...query, page: 1, cursorHistory: [] })}>
          <HyperGlassIcon name={loading ? 'spinner' : 'refresh'} size={14} className={loading ? 'hg-spin' : ''} />
          {loading ? '生成中…' : snapshot ? '重新生成' : '生成预览'}
        </button>
      </div>
      <LogSettingsPanel request={requestLogSettings} />
      {query.scope !== 'overview' && <form className="hg-diag-view-filters" onSubmit={(e) => {
        e.preventDefault();
        onQueryChange({ ...query, keyword: keyword.trim(), from: localTimeToUTC(from), to: localTimeToUTC(to), page: 1, cursorHistory: [] });
      }}>
        <strong>仅筛选当前查看内容（不影响 ZIP 导出）</strong>
        <div className="hg-diag-field-row">
          <AdaptivePicker label="级别" ariaLabel="查看日志级别" sheetTitle="筛选日志级别" variant="dual-line"
            value={query.level} options={VIEW_LEVEL_OPTIONS} busy={loading}
            onChange={level => onQueryChange({ ...query, level, page: 1, cursorHistory: [] })} />
          <AdaptivePicker label="来源" ariaLabel="查看日志来源" sheetTitle="筛选日志来源" variant="dual-line"
            value={query.source} options={sourceOptions} busy={loading}
            onChange={source => onQueryChange({ ...query, source, page: 1, cursorHistory: [] })} />
        </div>
        <div className="hg-diag-field-row">
          <label>开始时间（本地）<input type="datetime-local" value={from} disabled={loading} max={to || undefined} onChange={e => setFrom(e.target.value)} /></label>
          <label>结束时间（本地）<input type="datetime-local" value={to} disabled={loading} min={from || undefined} onChange={e => setTo(e.target.value)} /></label>
          <label>关键词<input type="search" value={keyword} maxLength={128} disabled={loading} onChange={e => setKeyword(e.target.value)} /></label>
        </div>
        <div className="hg-diag-field-row">
          <button type="submit" className="hg-btn hg-btn-glass hg-btn-sm" disabled={loading || Boolean(from && to && from > to)}>应用时间与关键词</button>
          <button type="button" className="hg-btn hg-btn-glass hg-btn-sm" disabled={loading} onClick={() => {
            setKeyword(''); setFrom(''); setTo(''); onQueryChange({ ...query, ...DEFAULT_VIEW_FILTERS });
          }}>清除查看筛选</button>
        </div>
      </form>}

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
      ) : snapshot && report ? (
        <>
          {summary && <section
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
          </section>}

          {report.scope.kind === 'plugins' && report.plugins.packages?.map(pkg =>
            <div className="hg-modal-info-box" key={pkg.id}>
              {pkg.name || pkg.id} · {pkg.installedVersion || '版本未知'} · 服务状态：
              {pkg.serviceStatus?.allowed === false ? '自定义服务名称，Hub 无法读取状态和日志' : pkg.serviceStatus?.activeState || '未知'}
            </div>)}
          {report.logs.enabled && <div className="hg-diagnostics-meta">
            <span>当前页 {logCount} 条{page ? ` / 筛选后共 ${page.totalEntries} 条` : ''}</span>
            {report.sectionStatus.logs !== 'ok' && <span role="status">部分来源无法读取，请检查下面的诊断详情。</span>}
            {!!report.logs.droppedUnsafeCount && <span>已过滤 {report.logs.droppedUnsafeCount} 条疑似敏感日志</span>}
            {!!report.logs.truncatedRecordCount && <span>采集时截断 {report.logs.truncatedRecordCount} 条过长记录</span>}
            {!!report.logs.unknownTimestampCount && <span>{report.logs.unknownTimestampCount} 条记录时间未知</span>}
            {logCount === 0 && <span>当前条件没有可显示日志（不代表没有发生故障）。</span>}
          </div>}
          {page && query.scope !== 'overview' && <nav className="hg-diag-field-row" aria-label="日志分页">
            <button type="button" className="hg-btn hg-btn-glass hg-btn-sm" disabled={loading || !query.cursorHistory.length}
              onClick={() => onQueryChange({ ...query, page: query.page - 1, cursorHistory: query.cursorHistory.slice(0, -1) })}>上一页</button>
            <span>第 {query.page} 页</span>
            <button type="button" className="hg-btn hg-btn-glass hg-btn-sm" disabled={loading || !page.hasMore || !page.nextCursor}
              onClick={() => {
                if (page.nextCursor) onQueryChange({ ...query, page: query.page + 1, cursorHistory: [...query.cursorHistory, page.nextCursor] });
              }}>下一页</button>
          </nav>}
          <div className="hg-diagnostics-meta tabular-nums">
            <span>Schema v{report.schemaVersion}</span>
            <span>当前页 {formatDiagnosticsBytes(snapshot.bytes)}（最多 200 条 / 256 KiB，摘要不等于导出文件）</span>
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
          {report.logs.enabled && logCount > 0 && <pre className="hg-diagnostics-preview" role="region" tabIndex={0} aria-label="当前页日志">
            {report.logs.entries.map(entry => `${entry.timestamp || '时间未知'} [${entry.level?.toUpperCase() || 'UNKNOWN'}] [${entry.source}] ${entry.message || ''}${entry.truncated ? '（已截断）' : ''}`).join('\n')}
          </pre>}
          <details open={!report.logs.enabled}>
            <summary>查看当前页 JSON 详情</summary>
          <pre
            className="hg-diagnostics-preview"
            role="region"
            aria-label="诊断快照预览"
            tabIndex={0}
            data-testid="hg-diagnostics-preview"
          >
            {snapshot.text}
          </pre>
          </details>
        </>
      ) : null}
    </div>
  );
};
