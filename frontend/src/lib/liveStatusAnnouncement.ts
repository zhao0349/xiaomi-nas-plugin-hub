export const DEFAULT_STATUS_DEBOUNCE_MS = 300;
export const DEFAULT_REANNOUNCE_RESET_MS = 24;

export interface StatusAnnouncementTimerAdapter {
  setTimeout(callback: () => void, delayMs: number): number;
  clearTimeout(timerId: number): void;
}

export interface StatusAnnouncementControllerOptions {
  defaultDelayMs?: number;
  reannounceResetDelayMs?: number;
  timer?: StatusAnnouncementTimerAdapter;
  onChange: (announcement: string) => void;
}

export interface StatusAnnouncementUpdateOptions {
  delayMs?: number;
  force?: boolean;
}

export interface StatusAnnouncementController {
  update: (message: string, options?: StatusAnnouncementUpdateOptions) => void;
  announceNow: (message: string, options?: { force?: boolean }) => void;
  dispose: () => void;
}

const defaultTimerAdapter: StatusAnnouncementTimerAdapter = {
  setTimeout(callback, delayMs) {
    return Number(globalThis.setTimeout(callback, delayMs));
  },
  clearTimeout(timerId) {
    globalThis.clearTimeout(timerId);
  },
};

function normalizeAnnouncementText(message: string): string {
  return String(message ?? '').trim();
}

/**
 * Coordinates debounced status-region announcements with:
 * - Initial-mount silence (first update establishes baseline without emitting).
 * - Configurable debounce delay (default 300ms; 0ms commits synchronously).
 * - Forced re-announcement of identical strings via a clear-and-reset cycle
 *   matching NotificationCenterProvider.tsx.
 */
export function createStatusAnnouncementController(
  options: StatusAnnouncementControllerOptions,
): StatusAnnouncementController {
  const defaultDelayMs = Math.max(0, options.defaultDelayMs ?? DEFAULT_STATUS_DEBOUNCE_MS);
  const reannounceResetDelayMs = Math.max(
    0,
    options.reannounceResetDelayMs ?? DEFAULT_REANNOUNCE_RESET_MS,
  );
  const timer = options.timer ?? defaultTimerAdapter;

  let initialized = false;
  let disposed = false;
  let settledMessage = '';
  let pendingMessage: string | null = null;
  let lastPublishedMessage = '';
  let debounceTimerId: number | null = null;
  let resetTimerId: number | null = null;

  const clearPendingTimers = () => {
    if (debounceTimerId !== null) {
      timer.clearTimeout(debounceTimerId);
      debounceTimerId = null;
    }
    pendingMessage = null;
    if (resetTimerId !== null) {
      timer.clearTimeout(resetTimerId);
      resetTimerId = null;
    }
  };

  const commit = (clean: string, force: boolean) => {
    if (disposed) {
      return;
    }
    if (!clean) {
      settledMessage = '';
      if (lastPublishedMessage !== '') {
        lastPublishedMessage = '';
        options.onChange('');
      }
      return;
    }
    settledMessage = clean;
    if (lastPublishedMessage === clean) {
      if (!force) {
        return;
      }
      lastPublishedMessage = '';
      options.onChange('');
      resetTimerId = timer.setTimeout(() => {
        resetTimerId = null;
        if (disposed) {
          return;
        }
        lastPublishedMessage = clean;
        options.onChange(clean);
      }, reannounceResetDelayMs);
      return;
    }
    lastPublishedMessage = clean;
    options.onChange(clean);
  };

  const update = (message: string, updateOptions?: StatusAnnouncementUpdateOptions) => {
    if (disposed) {
      return;
    }
    const clean = normalizeAnnouncementText(message);
    const force = Boolean(updateOptions?.force);
    const delayMs = Math.max(0, updateOptions?.delayMs ?? defaultDelayMs);

    if (!initialized && !force) {
      initialized = true;
      settledMessage = clean;
      return;
    }
    initialized = true;

    const hasPendingDebounce = debounceTimerId !== null;
    if (!force) {
      if (hasPendingDebounce && pendingMessage === clean) {
        if (delayMs > 0) {
          return;
        }
        clearPendingTimers();
        commit(clean, false);
        return;
      }
      if (clean === settledMessage) {
        if (hasPendingDebounce) {
          clearPendingTimers();
        }
        return;
      }
    }

    clearPendingTimers();

    if (!clean) {
      commit('', false);
      return;
    }

    if (delayMs === 0) {
      commit(clean, force);
      return;
    }

    pendingMessage = clean;
    debounceTimerId = timer.setTimeout(() => {
      debounceTimerId = null;
      pendingMessage = null;
      commit(clean, force);
    }, delayMs);
  };

  const announceNow = (message: string, announceOptions?: { force?: boolean }) => {
    update(message, { delayMs: 0, force: announceOptions?.force ?? true });
  };

  const dispose = () => {
    disposed = true;
    clearPendingTimers();
  };

  return { update, announceNow, dispose };
}

export interface MarketLiveStatusParams {
  marketVisible: boolean;
  loading: boolean;
  errorMessage: string | null;
  hasActiveSearch: boolean;
  filteredPluginCount: number;
  filteredWebAppCount: number;
  totalWebAppCount: number;
  webAppsLoading: boolean;
  activeCategoryLabel?: string;
}

export function formatMarketLiveStatusMessage(params: MarketLiveStatusParams): string {
  if (!params.marketVisible || params.loading || params.errorMessage) {
    return '';
  }

  const {
    hasActiveSearch,
    filteredPluginCount,
    filteredWebAppCount,
    totalWebAppCount,
    webAppsLoading,
    activeCategoryLabel,
  } = params;

  if (hasActiveSearch) {
    if (filteredPluginCount === 0 && filteredWebAppCount === 0) {
      return webAppsLoading
        ? '正在读取自定义 Web 应用列表并匹配搜索结果…'
        : '没有找到匹配的插件或自定义 Web 应用。';
    }
    if (filteredPluginCount === 0 && filteredWebAppCount > 0) {
      return `未找到匹配插件，已匹配 ${filteredWebAppCount} 个自定义 Web 应用`;
    }
    if (filteredWebAppCount > 0) {
      return `已找到 ${filteredPluginCount} 款插件和 ${filteredWebAppCount} 个自定义 Web 应用`;
    }
    if (webAppsLoading) {
      return `已找到 ${filteredPluginCount} 款插件，正在读取自定义 Web 应用列表…`;
    }
    if (totalWebAppCount > 0) {
      return `已找到 ${filteredPluginCount} 款插件，暂无匹配的自定义 Web 应用`;
    }
    return `已找到 ${filteredPluginCount} 款插件`;
  }

  if (filteredPluginCount === 0) {
    return '没有找到匹配的插件条目。';
  }

  const trimmedCategory = activeCategoryLabel?.trim();
  if (trimmedCategory && trimmedCategory !== '全部') {
    return `${trimmedCategory}分类共显示 ${filteredPluginCount} 款插件`;
  }
  return `当前显示 ${filteredPluginCount} 款插件`;
}

export interface OfficialAppsMonitorStatusParams {
  abnormalCount: number;
  normalCount: number;
}

export function formatOfficialAppsMonitorAnnouncement(
  params: OfficialAppsMonitorStatusParams,
): string {
  const { abnormalCount, normalCount } = params;
  if (abnormalCount <= 0 && normalCount <= 0) {
    return '';
  }
  if (abnormalCount > 0 && normalCount > 0) {
    return `其他应用监测：${abnormalCount} 个应用异常，${normalCount} 个应用正常运行`;
  }
  if (abnormalCount > 0) {
    return `其他应用监测：${abnormalCount} 个应用异常`;
  }
  return `其他应用监测：${normalCount} 个应用正常运行`;
}
