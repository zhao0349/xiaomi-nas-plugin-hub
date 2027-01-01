export interface StatusPillTooltipState {
  hovered: boolean;
  focused: boolean;
  clicked: boolean;
  dismissedByEscape: boolean;
}

export type StatusPillTooltipAction =
  | { type: 'pointerEnter' }
  | { type: 'pointerLeave' }
  | { type: 'focus' }
  | { type: 'blur' }
  | { type: 'toggleClick' }
  | { type: 'escapeDismiss' }
  | { type: 'outsideDismiss' };

export const INITIAL_STATUS_PILL_TOOLTIP_STATE: StatusPillTooltipState = {
  hovered: false,
  focused: false,
  clicked: false,
  dismissedByEscape: false,
};

export function isStatusPillTooltipOpen(state: StatusPillTooltipState): boolean {
  return !state.dismissedByEscape && (state.hovered || state.focused || state.clicked);
}

export function reduceStatusPillTooltipState(
  state: StatusPillTooltipState,
  action: StatusPillTooltipAction,
): StatusPillTooltipState {
  switch (action.type) {
    case 'pointerEnter':
      return {
        ...state,
        hovered: true,
        dismissedByEscape: false,
      };
    case 'pointerLeave':
      return {
        ...state,
        hovered: false,
        dismissedByEscape: state.focused || state.clicked ? state.dismissedByEscape : false,
      };
    case 'focus':
      return {
        ...state,
        focused: true,
        dismissedByEscape: false,
      };
    case 'blur':
      return {
        ...state,
        focused: false,
        clicked: false,
        dismissedByEscape: false,
      };
    case 'toggleClick': {
      const currentlyOpen = isStatusPillTooltipOpen(state);
      if (currentlyOpen && (state.clicked || state.focused)) {
        return {
          hovered: false,
          focused: false,
          clicked: false,
          dismissedByEscape: false,
        };
      }
      return {
        ...state,
        clicked: true,
        dismissedByEscape: false,
      };
    }
    case 'escapeDismiss':
      return {
        hovered: false,
        focused: state.focused,
        clicked: false,
        dismissedByEscape: true,
      };
    case 'outsideDismiss':
      return {
        hovered: false,
        focused: false,
        clicked: false,
        dismissedByEscape: false,
      };
    default:
      return state;
  }
}

export interface ChartSliderValueTextInput {
  position: number;
  total: number;
  timeLabel: string;
  metricLabel: string;
  formattedValue: string;
  pinned: boolean;
}

export function formatChartSliderValueText({
  position,
  total,
  timeLabel,
  metricLabel,
  formattedValue,
  pinned,
}: ChartSliderValueTextInput): string {
  const base = `第 ${position} / ${total} 点，${timeLabel}，${metricLabel} ${formattedValue}`;
  return pinned ? `${base}，已锁定` : base;
}
