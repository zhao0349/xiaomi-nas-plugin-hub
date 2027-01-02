// ============================================================================
// 2. Type B Task Completion ProgressBar Pure Logic (UI_UX_DESIGN.md §4.4)
// ============================================================================

export type TaskProgressStatus = 'transferring' | 'confirming' | 'completed' | 'paused' | 'error';

export interface TaskProgressPresentation {
  percent: number;
  widthPercent: number;
  tone: 'primary' | 'success' | 'warning' | 'danger';
  statusText: string;
  isIndeterminateConfirm: boolean;
}

export function resolveTaskProgressPresentation(
  rawPercent: number,
  serverConfirmedCompleted: boolean,
  status: TaskProgressStatus = 'transferring',
): TaskProgressPresentation {
  const clamped = Math.max(
    0,
    Math.min(100, Math.round(Number.isFinite(rawPercent) ? rawPercent : 0)),
  );

  if (status === 'error') {
    return {
      percent: clamped,
      widthPercent: clamped,
      tone: 'danger',
      statusText: `传输异常 · ${clamped}%`,
      isIndeterminateConfirm: false,
    };
  }

  if (status === 'paused') {
    return {
      percent: clamped,
      widthPercent: clamped,
      tone: 'warning',
      statusText: `已暂停 · ${clamped}%`,
      isIndeterminateConfirm: false,
    };
  }

  // Single source of truth: ONLY turn emerald green when serverConfirmedCompleted === true.
  // Even if status === 'completed', if serverConfirmedCompleted is false, stay in blue confirming state.
  if (serverConfirmedCompleted === true) {
    return {
      percent: 100,
      widthPercent: 100,
      tone: 'success',
      statusText: '已完成',
      isIndeterminateConfirm: false,
    };
  }

  if (clamped >= 100 || status === 'confirming' || status === 'completed') {
    return {
      percent: 100,
      widthPercent: 100,
      tone: 'primary',
      statusText: '已传输 100% · 正在确认',
      isIndeterminateConfirm: true,
    };
  }

  return {
    percent: clamped,
    widthPercent: clamped,
    tone: 'primary',
    statusText: `${clamped}%`,
    isIndeterminateConfirm: false,
  };
}
