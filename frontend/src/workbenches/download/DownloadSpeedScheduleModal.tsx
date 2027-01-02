import React from 'react';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { stepSpeedLimitValue } from './model';
import { type DownloadProviderId, WEEKDAY_LABELS } from './types';

export interface DownloadSpeedScheduleModalProps {
  providerId: DownloadProviderId;
  isOpen: boolean;
  mutationBusy: boolean;
  scheduleDraftEnabled: boolean;
  setScheduleDraftEnabled: React.Dispatch<React.SetStateAction<boolean>>;
  scheduleDraftAltDl: number;
  setScheduleDraftAltDl: React.Dispatch<React.SetStateAction<number>>;
  scheduleDraftAltUl: number;
  setScheduleDraftAltUl: React.Dispatch<React.SetStateAction<number>>;
  scheduleDraftGrid: boolean[][];
  scheduleModalError: string | null;
  onClose: () => void;
  onSave: () => void;
  onToggleCell: (dayIdx: number, hourIdx: number) => void;
  onApplyPreset: (preset: 'weekday_night' | 'daily_night' | 'all_day' | 'clear') => void;
}

export const DownloadSpeedScheduleModal: React.FC<DownloadSpeedScheduleModalProps> = ({
  providerId,
  isOpen,
  mutationBusy,
  scheduleDraftEnabled,
  setScheduleDraftEnabled,
  scheduleDraftAltDl,
  setScheduleDraftAltDl,
  scheduleDraftAltUl,
  setScheduleDraftAltUl,
  scheduleDraftGrid,
  scheduleModalError,
  onClose,
  onSave,
  onToggleCell,
  onApplyPreset,
}) => (
  <HyperGlassModal
    isOpen={isOpen}
    modalId={`download-schedule-modal-${providerId}`}
    title="每周备用限速计划"
    closeDisabled={mutationBusy}
    triggerElementId="download-schedule-open-btn"
    backdropTestId="download-schedule-modal"
    closeAriaLabel="关闭每周限速计划弹窗"
    closeTestId="download-schedule-close-btn"
    onClose={onClose}
    footer={({ onRequestClose }) => (
      <>
        <button type="button" className="hg-btn" disabled={mutationBusy} onClick={onRequestClose}>
          取消
        </button>
        <button
          type="button"
          className="hg-btn hg-btn-primary"
          disabled={mutationBusy}
          onClick={onSave}
          data-testid="download-schedule-save-btn"
        >
          {mutationBusy ? '正在保存…' : '保存计划'}
        </button>
      </>
    )}
  >
    <div className="hg-workbench-stack" style={{ gap: 14 }}>
      <HyperGlassCheckbox
        checked={scheduleDraftEnabled}
        onChange={(next) => setScheduleDraftEnabled(next)}
        disabled={mutationBusy}
        testId="download-schedule-enabled-checkbox"
        label="启用每周备用限速时段（按 NAS 本地时间判定：高亮时段应用下方备用限速，其余时段使用默认全局限速）"
      />

      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
        <div className="hg-stepper-box" data-testid="download-schedule-alt-dl-stepper">
          <span style={{ fontSize: 12, color: 'var(--text-secondary)', fontWeight: 600 }}>
            备用下载限速
          </span>
          <button
            type="button"
            className="hg-stepper-btn"
            aria-label="降低备用下载限速"
            disabled={mutationBusy}
            onClick={() => setScheduleDraftAltDl((v) => stepSpeedLimitValue(v, -5, 5, 500))}
          >
            −
          </button>
          <span className="hg-stepper-val" data-testid="download-schedule-alt-dl-val">
            {scheduleDraftAltDl} MiB/s
          </span>
          <button
            type="button"
            className="hg-stepper-btn"
            aria-label="提高备用下载限速"
            disabled={mutationBusy}
            onClick={() => setScheduleDraftAltDl((v) => stepSpeedLimitValue(v, 5, 5, 500))}
          >
            +
          </button>
        </div>

        <div className="hg-stepper-box" data-testid="download-schedule-alt-ul-stepper">
          <span style={{ fontSize: 12, color: 'var(--text-secondary)', fontWeight: 600 }}>
            备用上传限速
          </span>
          <button
            type="button"
            className="hg-stepper-btn"
            aria-label="降低备用上传限速"
            disabled={mutationBusy}
            onClick={() => setScheduleDraftAltUl((v) => stepSpeedLimitValue(v, -2, 1, 200))}
          >
            −
          </button>
          <span className="hg-stepper-val" data-testid="download-schedule-alt-ul-val">
            {scheduleDraftAltUl} MiB/s
          </span>
          <button
            type="button"
            className="hg-stepper-btn"
            aria-label="提高备用上传限速"
            disabled={mutationBusy}
            onClick={() => setScheduleDraftAltUl((v) => stepSpeedLimitValue(v, 2, 1, 200))}
          >
            +
          </button>
        </div>
      </div>

      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
        <span style={{ fontSize: 12, color: 'var(--text-secondary)' }}>快速模板：</span>
        <button
          type="button"
          className="hg-btn hg-btn-sm"
          disabled={mutationBusy}
          onClick={() => onApplyPreset('weekday_night')}
          data-testid="download-schedule-preset-weekday-night"
        >
          工作日夜间 (00-08)
        </button>
        <button
          type="button"
          className="hg-btn hg-btn-sm"
          disabled={mutationBusy}
          onClick={() => onApplyPreset('daily_night')}
          data-testid="download-schedule-preset-daily-night"
        >
          每日夜间 (00-08)
        </button>
        <button
          type="button"
          className="hg-btn hg-btn-sm"
          disabled={mutationBusy}
          onClick={() => onApplyPreset('all_day')}
        >
          全周备用
        </button>
        <button
          type="button"
          className="hg-btn hg-btn-sm"
          disabled={mutationBusy}
          onClick={() => onApplyPreset('clear')}
        >
          清空
        </button>
      </div>

      <div style={{ overflowX: 'auto', maxWidth: '100%' }} data-testid="download-schedule-grid">
        <div style={{ minWidth: 460 }}>
          <div
            style={{
              display: 'grid',
              gridTemplateColumns: '42px repeat(24, minmax(16px, 1fr))',
              gap: 2,
              alignItems: 'center',
              marginBottom: 4,
              fontSize: 10,
              color: 'var(--text-secondary)',
              textAlign: 'center',
            }}
          >
            <span />
            {Array.from({ length: 24 }, (_, h) => (
              <span key={h} className="hg-tabular-nums">
                {h % 2 === 0 ? String(h).padStart(2, '0') : ''}
              </span>
            ))}
          </div>
          {WEEKDAY_LABELS.map((dayLabel, dayIdx) => (
            <div
              key={dayLabel}
              style={{
                display: 'grid',
                gridTemplateColumns: '42px repeat(24, minmax(16px, 1fr))',
                gap: 2,
                alignItems: 'center',
                marginBottom: 3,
              }}
            >
              <span style={{ fontSize: 12, color: 'var(--text-secondary)', fontWeight: 500 }}>
                {dayLabel}
              </span>
              {Array.from({ length: 24 }, (_, hourIdx) => {
                const active = Boolean(scheduleDraftGrid[dayIdx]?.[hourIdx]);
                return (
                  <button
                    key={hourIdx}
                    type="button"
                    aria-label={`${dayLabel} ${String(hourIdx).padStart(2, '0')}:00`}
                    aria-pressed={active}
                    disabled={mutationBusy}
                    onClick={() => onToggleCell(dayIdx, hourIdx)}
                    data-testid={`download-schedule-cell-${dayIdx}-${hourIdx}`}
                    style={{
                      height: 20,
                      borderRadius: 4,
                      border: active
                        ? '1px solid var(--accent-primary, #3b82f6)'
                        : '1px solid var(--border-subtle, rgba(128,128,128,0.28))',
                      background: active
                        ? 'var(--accent-primary, #3b82f6)'
                        : 'var(--surface-muted, rgba(128,128,128,0.12))',
                      cursor: mutationBusy ? 'not-allowed' : 'pointer',
                      padding: 0,
                    }}
                  />
                );
              })}
            </div>
          ))}
        </div>
      </div>

      {scheduleModalError ? (
        <div role="alert" className="hg-modal-danger-box">{scheduleModalError}</div>
      ) : null}
    </div>
  </HyperGlassModal>
);
