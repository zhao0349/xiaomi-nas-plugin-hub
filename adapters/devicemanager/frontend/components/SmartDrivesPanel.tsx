import React from 'react';
import { AdaptivePicker } from '../../../../frontend/src/components/AdaptivePicker';
import { HyperGlassCheckbox } from '../../../../frontend/src/components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../../../../frontend/src/components/HyperGlassIcon';
import { HyperGlassNumberInput } from '../../../../frontend/src/components/HyperGlassNumberInput';
import { ProgressBar } from '../../../../frontend/src/components/ProgressBar';
import type { DetailsSnapshotPayload } from '../runtime/types';
import type {
  SmartActiveTest,
  SmartDriveViewModel,
  SmartScheduleConfig,
  SmartScheduleFrequency,
  SmartTestHistoryItem,
} from '../state/hardwareModels';
import { formatRemainingDurationZh, formatWallClockTime } from '../state/pollingAndFormat';

export interface PendingWakeConfirm {
  device: string;
  action: 'short' | 'long';
  powerState?: 'standby' | 'unknown';
}

export interface SmartDrivesPanelProps {
  details: DetailsSnapshotPayload | null;
  driveModels: SmartDriveViewModel[];
  drivesHeaderLabel: string;
  activeSmartTests: Record<string, SmartActiveTest>;
  smartTestHistory: SmartTestHistoryItem[];
  smartActionBusy: Record<string, boolean>;
  pendingWakeConfirm: PendingWakeConfirm | null;
  onDismissWakeConfirm: () => void;
  onSmartTestAction: (
    device: string,
    action: 'short' | 'long' | 'abort',
    options?: { confirmWake?: boolean; isStandby?: boolean },
  ) => void;
  schedulerOpen: boolean;
  onToggleScheduler: () => void;
  scheduleDraft: SmartScheduleConfig;
  onScheduleDraftChange: (updater: (prev: SmartScheduleConfig) => SmartScheduleConfig) => void;
  scheduleSaving: boolean;
  onSaveSchedule: () => void;
}

export const SmartDrivesPanel: React.FC<SmartDrivesPanelProps> = ({
  details,
  driveModels,
  drivesHeaderLabel,
  activeSmartTests,
  smartTestHistory,
  smartActionBusy,
  pendingWakeConfirm,
  onDismissWakeConfirm,
  onSmartTestAction,
  schedulerOpen,
  onToggleScheduler,
  scheduleDraft,
  onScheduleDraftChange,
  scheduleSaving,
  onSaveSchedule,
}) => (
  <section className="hg-dm-panel" aria-label="物理硬盘与 SMART 健康">
    <div className="hg-dm-panel-head">
      <div className="hg-dm-panel-title-wrap">
        <span className="hg-dm-section-icon" aria-hidden="true">
          <HyperGlassIcon name="drive-smart" size={18} />
        </span>
        <div>
          <h2 className="hg-dm-panel-title">物理硬盘与 SMART 健康（休眠保护）</h2>
        </div>
      </div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
        <span id="drivesMeta" className="hg-dm-cache-tag tabular-nums">
          {drivesHeaderLabel}
        </span>
        <button
          type="button"
          id="smartSchedulerToggle"
          className="hg-dm-btn-sm"
          aria-expanded={schedulerOpen}
          onClick={onToggleScheduler}
        >
          {schedulerOpen ? '收起定时计划' : '定时自检计划'}
        </button>
      </div>
    </div>

    <div id="drivesList" className="hg-dm-drives-grid">
      {driveModels.length === 0 ? (
        <div className="hg-dm-empty-box">
          {details === null || details.drives === undefined
            ? '正在读取物理磁盘 SMART 状态…'
            : details.drives.available === false
              ? '未检测到物理磁盘或当前环境不支持 lsblk / smartctl'
              : '暂无匹配的物理磁盘'}
        </div>
      ) : (
        driveModels.map((drv) => {
          const activeTest = activeSmartTests[drv.device];
          const driveHistory = smartTestHistory.filter((h) => h.device === drv.device).slice(0, 3);
          const isBusy = Boolean(smartActionBusy[drv.device]);
          const wakeConfirm =
            pendingWakeConfirm && pendingWakeConfirm.device === drv.device ? pendingWakeConfirm : null;
          return (
            <article
              key={drv.device}
              className={`hg-dm-drive-card${drv.standby ? ' is-standby' : ''}`}
            >
              <div className="hg-dm-drive-head">
                <div className="hg-dm-drive-title-group">
                  <span className="hg-dm-drive-dev tabular-nums">{drv.device}</span>
                  <strong className="hg-dm-drive-model">{drv.model}</strong>
                </div>
                <span className={`hg-dm-status-pill hg-pill-${drv.badgeTone}`}>
                  {drv.standby && <HyperGlassIcon name="standby-moon" size={13} />}
                  <span>{drv.badgeLabel}</span>
                </span>
              </div>

              <div className="hg-dm-drive-meta tabular-nums">
                <span>{drv.capacityText}</span>
                <span>·</span>
                <span>{drv.mediaTypeText}</span>
                <span>·</span>
                <span>{drv.serialText}</span>
              </div>

              {drv.standbyNotice ? (
                <div className="hg-dm-standby-banner">
                  <HyperGlassIcon name="standby-moon" size={15} />
                  <span>{drv.standbyNotice}</span>
                </div>
              ) : (
                <div className="hg-dm-drive-stats tabular-nums">
                  <div className="hg-dm-drive-stat">
                    <span>盘体温度</span>
                    <strong>{drv.temperatureText}</strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>通电时长</span>
                    <strong>{drv.powerOnHoursText}</strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>重映射扇区</span>
                    <strong className={drv.hasSectorWarning ? 'hg-tone-warn' : ''}>
                      {drv.reallocatedText}
                    </strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>待映射/不可纠错</span>
                    <strong className={drv.hasSectorWarning ? 'hg-tone-warn' : ''}>
                      {drv.pendingText} / {drv.uncorrectableText}
                    </strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>CRC 通信错误</span>
                    <strong>{drv.crcErrorsText}</strong>
                  </div>
                </div>
              )}

              {activeTest && (
                <div className="hg-dm-test-progress">
                  <div className="hg-dm-test-progress-head tabular-nums">
                    <strong>
                      正在执行 {activeTest.testType === 'short' ? '快速自检' : '扩展自检'}（{activeTest.progressPercent}%）
                    </strong>
                    <span>预计剩余 {formatRemainingDurationZh(activeTest.remainingSec)}</span>
                  </div>
                  <ProgressBar
                    ariaLabel={`${drv.device} SMART 自检进度`}
                    spec={{
                      kind: 'task',
                      percent: activeTest.progressPercent,
                      phase: 'running',
                    }}
                  />
                </div>
              )}

              {wakeConfirm && (
                <div className="hg-dm-wake-confirm" role="alert">
                  <span>
                    {wakeConfirm.powerState === 'unknown'
                      ? `硬盘 ${drv.device} 当前电源状态未知（可能处于休眠态）。启动${wakeConfirm.action === 'short' ? '快速' : '扩展'}自检可能唤醒磁盘，是否确认继续？`
                      : `硬盘 ${drv.device} 当前处于休眠态。启动${wakeConfirm.action === 'short' ? '快速' : '扩展'}自检将唤醒磁盘，是否确认继续？`}
                  </span>
                  <div className="hg-dm-wake-confirm-actions">
                    <button
                      type="button"
                      className="hg-dm-btn-sm is-primary"
                      disabled={isBusy}
                      onClick={() =>
                        onSmartTestAction(drv.device, wakeConfirm.action, {
                          confirmWake: true,
                          isStandby: drv.standby,
                        })
                      }
                    >
                      {wakeConfirm.powerState === 'unknown' ? '确认继续并开始自检' : '确认唤醒并开始自检'}
                    </button>
                    <button
                      type="button"
                      className="hg-dm-btn-sm"
                      disabled={isBusy}
                      onClick={onDismissWakeConfirm}
                    >
                      取消
                    </button>
                  </div>
                </div>
              )}

              <div className="hg-dm-drive-actions">
                {activeTest ? (
                  <button
                    type="button"
                    className="hg-dm-btn-sm is-danger"
                    disabled={isBusy}
                    onClick={() => onSmartTestAction(drv.device, 'abort')}
                  >
                    中止自检
                  </button>
                ) : (
                  <>
                    <button
                      type="button"
                      className="hg-dm-btn-sm"
                      disabled={isBusy}
                      onClick={() =>
                        onSmartTestAction(drv.device, 'short', { isStandby: drv.standby })
                      }
                    >
                      快速自检
                    </button>
                    <button
                      type="button"
                      className="hg-dm-btn-sm"
                      disabled={isBusy}
                      onClick={() =>
                        onSmartTestAction(drv.device, 'long', { isStandby: drv.standby })
                      }
                    >
                      扩展自检
                    </button>
                  </>
                )}
              </div>

              {driveHistory.length > 0 && (
                <div className="hg-dm-test-history tabular-nums">
                  <strong>近期自检记录</strong>
                  {driveHistory.map((item) => (
                    <div key={item.id} className="hg-dm-test-history-row">
                      <span>
                        {item.testType === 'short' ? '快速' : '扩展'} ·{' '}
                        {item.source === 'scheduled' ? '定时' : '手动'} ·{' '}
                        {item.status === 'passed'
                          ? '通过'
                          : item.status === 'aborted'
                            ? '已中止'
                            : item.status === 'unknown'
                              ? '结果未知'
                              : '异常'}
                      </span>
                      <span>{formatWallClockTime(item.finishedAtMs, false)}</span>
                    </div>
                  ))}
                </div>
              )}
            </article>
          );
        })
      )}
    </div>

    {schedulerOpen && (
      <div id="smartSchedulerPanel" className="hg-dm-subpanel" role="region" aria-label="SMART 定时自检计划">
        <div className="hg-dm-subpanel-head">
          <strong>SMART 定时自检计划</strong>
          <HyperGlassCheckbox
            id="smartSkipStandby"
            checked={scheduleDraft.skipStandby}
            label="跳过休眠硬盘（不主动唤醒待机磁盘）"
            onChange={(checked) => {
              onScheduleDraftChange((prev) => ({ ...prev, skipStandby: checked }));
            }}
          />
        </div>
        <div className="hg-dm-config-grid">
          {(
            [
              { key: 'quick', label: '快速自检（Quick Test）' },
              { key: 'extended', label: '扩展自检（Extended Test）' },
            ] as const
          ).map(({ key, label }) => {
            const cfg = scheduleDraft[key];
            return (
              <div key={key} className="hg-dm-config-card">
                <div className="hg-dm-config-row">
                  <HyperGlassCheckbox
                    id={`sched-${key}-enabled`}
                    checked={cfg.enabled}
                    label={<strong>{label}</strong>}
                    onChange={(checked) => {
                      onScheduleDraftChange((prev) => ({
                        ...prev,
                        [key]: { ...prev[key], enabled: checked },
                      }));
                    }}
                  />
                </div>
                <div className="hg-dm-config-row">
                  <label htmlFor={`sched-${key}-freq`}>周期</label>
                  <AdaptivePicker<SmartScheduleFrequency>
                    id={`sched-${key}-freq`}
                    ariaLabel={`${label}周期`}
                    sheetTitle={`选择${label}周期`}
                    variant="dual-line"
                    options={[
                      { value: 'daily', label: '每日' },
                      { value: 'weekly', label: '每周' },
                      { value: 'monthly', label: '每月' },
                    ]}
                    value={cfg.frequency}
                    onChange={(nextVal) => {
                      onScheduleDraftChange((prev) => ({
                        ...prev,
                        [key]: { ...prev[key], frequency: nextVal },
                      }));
                    }}
                  />
                </div>
                {cfg.frequency === 'weekly' && (
                  <div className="hg-dm-config-row">
                    <label htmlFor={`sched-${key}-dow`}>星期</label>
                    <AdaptivePicker<string>
                      id={`sched-${key}-dow`}
                      ariaLabel={`${label}星期`}
                      sheetTitle={`选择${label}星期`}
                      variant="dual-line"
                      options={['周一', '周二', '周三', '周四', '周五', '周六', '周日'].map(
                        (name, idx) => ({ value: String(idx), label: name }),
                      )}
                      value={String(cfg.dayOfWeek)}
                      onChange={(nextVal) => {
                        onScheduleDraftChange((prev) => ({
                          ...prev,
                          [key]: { ...prev[key], dayOfWeek: Number(nextVal) },
                        }));
                      }}
                    />
                  </div>
                )}
                {cfg.frequency === 'monthly' && (
                  <div className="hg-dm-config-row">
                    <label htmlFor={`sched-${key}-dom`}>每月日期</label>
                    <HyperGlassNumberInput
                      id={`sched-${key}-dom`}
                      aria-label={`${label}每月日期`}
                      min={1}
                      max={28}
                      value={cfg.dayOfMonth}
                      onChange={(raw) => {
                        onScheduleDraftChange((prev) => ({
                          ...prev,
                          [key]: { ...prev[key], dayOfMonth: Math.max(1, Math.min(28, Number(raw) || 1)) },
                        }));
                      }}
                    />
                  </div>
                )}
                <div className="hg-dm-config-row">
                  <label htmlFor={`sched-${key}-hour`}>执行时间（时:分）</label>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                    <HyperGlassNumberInput
                      id={`sched-${key}-hour`}
                      aria-label={`${label}小时`}
                      min={0}
                      max={23}
                      stepper={false}
                      value={cfg.hour}
                      onChange={(raw) => {
                        onScheduleDraftChange((prev) => ({
                          ...prev,
                          [key]: { ...prev[key], hour: Math.max(0, Math.min(23, Number(raw) || 0)) },
                        }));
                      }}
                    />
                    <span>:</span>
                    <HyperGlassNumberInput
                      id={`sched-${key}-min`}
                      aria-label={`${label}分钟`}
                      min={0}
                      max={59}
                      stepper={false}
                      value={cfg.minute}
                      onChange={(raw) => {
                        onScheduleDraftChange((prev) => ({
                          ...prev,
                          [key]: { ...prev[key], minute: Math.max(0, Math.min(59, Number(raw) || 0)) },
                        }));
                      }}
                    />
                  </div>
                </div>
              </div>
            );
          })}
        </div>
        <div className="hg-dm-drive-actions">
          <button
            type="button"
            id="saveSmartScheduleBtn"
            className="hg-dm-btn-sm is-primary"
            disabled={scheduleSaving}
            onClick={onSaveSchedule}
          >
            {scheduleSaving ? '正在保存…' : '保存定时计划'}
          </button>
        </div>
      </div>
    )}
  </section>
);
