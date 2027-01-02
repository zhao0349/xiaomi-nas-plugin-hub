import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { HyperGlassCheckbox } from '../../../frontend/src/components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import { SegmentedControl } from '../../../frontend/src/components/SegmentedControl';
import { copyTextToClipboard } from '../../../frontend/src/lib/clipboard';
import { triggerBrowserBlobDownload } from '../../../frontend/src/lib/nasDownload';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
} from '../../../frontend/src/lib/workbenchClient';
import {
  DEFAULT_DOCKER_LOG_TAIL,
  DOCKER_LOG_MAX_CONSECUTIVE_ERRORS,
  DOCKER_LOG_MAX_LINES,
  DOCKER_LOG_POLL_INTERVAL_MS,
  DOCKER_LOG_TAIL_OPTIONS,
  EMPTY_DOCKER_LOGS_SESSION_STATE,
  applyDockerLogsPollSuccess,
  buildDockerLogsApiPath,
  canExportDockerLogs,
  filterDockerLogLines,
  formatDockerLogFilename,
  formatDockerLogLines,
  splitDockerLogLines,
  type DockerLogTailOption,
  type DockerLogsSessionState,
} from './logDisplayModel';
import type { DockerContainerItem } from './model';

export interface UseContainerLogsModalOptions {
  containers: DockerContainerItem[];
  setStatusNotice: (notice: string | null) => void;
}

export function useContainerLogsModal({
  containers,
  setStatusNotice,
}: UseContainerLogsModalOptions) {
  const [logContainer, setLogContainer] = useState<DockerContainerItem | null>(null);
  const [logTail, setLogTail] = useState<DockerLogTailOption>(DEFAULT_DOCKER_LOG_TAIL);
  const [logRefreshNonce, setLogRefreshNonce] = useState<number>(0);
  const [liveLogsState, setLiveLogsState] = useState<DockerLogsSessionState>(
    EMPTY_DOCKER_LOGS_SESSION_STATE,
  );
  const [liveLogsLoading, setLiveLogsLoading] = useState<boolean>(false);
  const [logTimestamps, setLogTimestamps] = useState<boolean>(false);
  const [logFollow, setLogFollow] = useState<boolean>(false);
  const [logQuery, setLogQuery] = useState<string>('');

  const logSinceRef = useRef<string | null>(null);
  const logPollTimerRef = useRef<number | null>(null);
  const logControllerRef = useRef<AbortController | null>(null);
  const logFollowControllerRef = useRef<AbortController | null>(null);
  const logOutputRef = useRef<HTMLPreElement | null>(null);
  const logPinnedToBottomRef = useRef<boolean>(true);
  const logConsecutiveErrorsRef = useRef<number>(0);
  const logInitialLoadingRef = useRef<boolean>(false);

  useEffect(() => {
    return () => {
      if (logPollTimerRef.current !== null && typeof window !== 'undefined') {
        window.clearTimeout(logPollTimerRef.current);
        logPollTimerRef.current = null;
      }
      logControllerRef.current?.abort();
      logControllerRef.current = null;
      logFollowControllerRef.current?.abort();
      logFollowControllerRef.current = null;
    };
  }, []);

  const resetLogsSessionState = useCallback(() => {
    if (logPollTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(logPollTimerRef.current);
      logPollTimerRef.current = null;
    }
    logControllerRef.current?.abort();
    logControllerRef.current = null;
    logFollowControllerRef.current?.abort();
    logFollowControllerRef.current = null;
    logSinceRef.current = null;
    logConsecutiveErrorsRef.current = 0;
    logPinnedToBottomRef.current = true;
    logInitialLoadingRef.current = false;
    setLogFollow(false);
    setLogQuery('');
    setLiveLogsState(EMPTY_DOCKER_LOGS_SESSION_STATE);
    setLiveLogsLoading(false);
  }, []);

  const resetAllLogsState = useCallback(() => {
    resetLogsSessionState();
    setLogContainer(null);
    setLogTail(DEFAULT_DOCKER_LOG_TAIL);
    setLogTimestamps(false);
    setLogRefreshNonce(0);
  }, [resetLogsSessionState]);

  const handleOpenLogsModal = useCallback(
    (container: DockerContainerItem) => {
      resetLogsSessionState();
      setLogContainer(container);
    },
    [resetLogsSessionState],
  );

  const handleCloseLogsModal = useCallback(() => {
    resetLogsSessionState();
    setLogContainer(null);
  }, [resetLogsSessionState]);

  const closeIfMatchingContainer = useCallback(
    (containerId: string) => {
      if (logContainer?.id === containerId) {
        resetLogsSessionState();
        setLogContainer(null);
      }
    },
    [logContainer?.id, resetLogsSessionState],
  );

  const activeLogContainer = useMemo(
    () =>
      logContainer
        ? containers.find((item) => item.id === logContainer.id) ?? logContainer
        : null,
    [containers, logContainer],
  );

  useEffect(() => {
    if (
      logFollow &&
      activeLogContainer &&
      activeLogContainer.state !== 'running' &&
      activeLogContainer.state !== 'restarting'
    ) {
      setLogFollow(false);
      setStatusNotice('容器已停止运行，已自动停止日志实时跟随。');
    }
  }, [activeLogContainer, logFollow, setStatusNotice]);

  useEffect(() => {
    if (!logContainer) {
      logControllerRef.current?.abort();
      logControllerRef.current = null;
      logSinceRef.current = null;
      logInitialLoadingRef.current = false;
      setLiveLogsState(EMPTY_DOCKER_LOGS_SESSION_STATE);
      setLiveLogsLoading(false);
      return;
    }
    if (typeof window === 'undefined') {
      setLiveLogsState({
        lines: [],
        error: '尚未连接到容器实时日志接口，暂无法读取容器日志。',
        truncated: false,
        possibleGap: false,
      });
      setLiveLogsLoading(false);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setLiveLogsState({
        lines: [],
        error: '尚未连接到容器实时日志接口，暂无法读取容器日志。',
        truncated: false,
        possibleGap: false,
      });
      setLiveLogsLoading(false);
      return;
    }
    logControllerRef.current?.abort();
    const controller = new AbortController();
    logControllerRef.current = controller;
    logSinceRef.current = null;
    logConsecutiveErrorsRef.current = 0;
    logPinnedToBottomRef.current = true;
    logInitialLoadingRef.current = true;
    setLiveLogsLoading(true);
    setLiveLogsState(EMPTY_DOCKER_LOGS_SESSION_STATE);
    // Always request timestamps internally so follow deduplication distinguishes
    // identical log lines emitted at different times; logTimestamps only controls display.
    const logsPath = buildDockerLogsApiPath(logContainer.id, {
      tail: logTail,
      timestamps: true,
    });
    void workbenchApiGet<{
      ok?: boolean;
      logs?: string;
      truncated?: boolean;
      fetchedAt?: string;
      error?: string;
    }>(ctx, logsPath, {
      timeoutMs: 6000,
      signal: controller.signal,
    }).then((res) => {
      if (controller.signal.aborted) {
        return;
      }
      logInitialLoadingRef.current = false;
      setLiveLogsLoading(false);
      if (!res.ok || !res.data || res.data.ok !== true) {
        setLiveLogsState({
          lines: [],
          error: res.timedOut
            ? '读取容器实时日志超时，请稍后重试。'
            : res.error || '读取容器实时日志失败，请稍后重试。',
          truncated: false,
          possibleGap: false,
        });
        return;
      }
      const nextLines = splitDockerLogLines(
        typeof res.data.logs === 'string' ? res.data.logs : '',
      ).slice(-DOCKER_LOG_MAX_LINES);
      setLiveLogsState({
        lines: nextLines,
        error: null,
        truncated: Boolean(res.data.truncated),
        possibleGap: false,
      });
      if (typeof res.data.fetchedAt === 'string' && res.data.fetchedAt.trim()) {
        logSinceRef.current = res.data.fetchedAt.trim();
      }
    });
    return () => {
      controller.abort();
      if (logControllerRef.current === controller) {
        logControllerRef.current = null;
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Keyed on logContainer?.id so container object refresh does not restart log loading.
  }, [logContainer?.id, logTail, logRefreshNonce]);

  useEffect(() => {
    if (!logContainer || !logFollow || typeof window === 'undefined') {
      if (logPollTimerRef.current !== null && typeof window !== 'undefined') {
        window.clearTimeout(logPollTimerRef.current);
        logPollTimerRef.current = null;
      }
      logFollowControllerRef.current?.abort();
      logFollowControllerRef.current = null;
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setLogFollow(false);
      return;
    }
    let cancelled = false;

    const scheduleNext = () => {
      if (cancelled) {
        return;
      }
      logPollTimerRef.current = window.setTimeout(() => {
        logPollTimerRef.current = null;
        if (cancelled) {
          return;
        }
        if (logInitialLoadingRef.current) {
          scheduleNext();
          return;
        }
        const pollController = new AbortController();
        logFollowControllerRef.current?.abort();
        logFollowControllerRef.current = pollController;
        const usedSince = logSinceRef.current;
        const pollPath = buildDockerLogsApiPath(logContainer.id, {
          tail: logTail,
          timestamps: true,
          since: usedSince,
        });
        void workbenchApiGet<{
          ok?: boolean;
          logs?: string;
          truncated?: boolean;
          fetchedAt?: string;
          error?: string;
        }>(ctx, pollPath, {
          timeoutMs: 6000,
          signal: pollController.signal,
        }).then((res) => {
          if (cancelled || pollController.signal.aborted) {
            return;
          }
          if (!res.ok || !res.data || res.data.ok !== true) {
            logConsecutiveErrorsRef.current += 1;
            if (
              res.status === 404 ||
              logConsecutiveErrorsRef.current >= DOCKER_LOG_MAX_CONSECUTIVE_ERRORS
            ) {
              setLogFollow(false);
              setStatusNotice('日志实时跟随连续请求失败，已自动停止。');
              return;
            }
            scheduleNext();
            return;
          }
          logConsecutiveErrorsRef.current = 0;
          if (typeof res.data.fetchedAt === 'string' && res.data.fetchedAt.trim()) {
            logSinceRef.current = res.data.fetchedAt.trim();
          }
          if (typeof res.data.logs === 'string' && res.data.logs.trim()) {
            const outputEl = logOutputRef.current;
            if (outputEl) {
              const distanceFromBottom =
                outputEl.scrollHeight - outputEl.scrollTop - outputEl.clientHeight;
              logPinnedToBottomRef.current = distanceFromBottom <= 48;
            }
          }
          const parsedTailLimit = Number.parseInt(logTail, 10);
          setLiveLogsState((prev) =>
            applyDockerLogsPollSuccess(
              prev,
              { logs: res.data?.logs, truncated: res.data?.truncated },
              {
                maxLines: DOCKER_LOG_MAX_LINES,
                tailLimit: usedSince ? parsedTailLimit : undefined,
              },
            ),
          );
          scheduleNext();
        });
      }, DOCKER_LOG_POLL_INTERVAL_MS);
    };

    scheduleNext();
    return () => {
      cancelled = true;
      if (logPollTimerRef.current !== null) {
        window.clearTimeout(logPollTimerRef.current);
        logPollTimerRef.current = null;
      }
      logFollowControllerRef.current?.abort();
      logFollowControllerRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Keyed on logContainer?.id so container object refresh does not restart log follow polling.
  }, [logContainer?.id, logFollow, logTail, logRefreshNonce, setStatusNotice]);

  const displayedLogsLines = useMemo(
    () => formatDockerLogLines(liveLogsState.lines, logTimestamps),
    [liveLogsState.lines, logTimestamps],
  );

  const filteredLogs = useMemo(
    () => filterDockerLogLines(displayedLogsLines, logQuery),
    [displayedLogsLines, logQuery],
  );

  const canExportLogs = canExportDockerLogs({
    loading: liveLogsLoading,
    error: liveLogsState.error,
    filteredLineCount: filteredLogs.lines.length,
  });

  useEffect(() => {
    if (!logFollow || !logPinnedToBottomRef.current) {
      return;
    }
    const outputEl = logOutputRef.current;
    if (outputEl) {
      outputEl.scrollTop = outputEl.scrollHeight;
    }
  }, [filteredLogs.lines, logFollow]);

  const handleLogsScroll = useCallback(() => {
    const outputEl = logOutputRef.current;
    if (!outputEl) {
      return;
    }
    const distanceFromBottom =
      outputEl.scrollHeight - outputEl.scrollTop - outputEl.clientHeight;
    logPinnedToBottomRef.current = distanceFromBottom <= 48;
  }, []);

  const handleCopyLogs = useCallback(async () => {
    if (filteredLogs.lines.length === 0) {
      return;
    }
    const copied = await copyTextToClipboard(filteredLogs.lines.join('\n'), {
      restoreFocusOnFailure: true,
    });
    setStatusNotice(
      copied
        ? `已复制 ${filteredLogs.lines.length} 行容器日志到剪贴板。`
        : '复制容器日志失败，请手动选中复制。',
    );
  }, [filteredLogs.lines, setStatusNotice]);

  const handleDownloadLogs = useCallback(() => {
    if (!logContainer || filteredLogs.lines.length === 0) {
      return;
    }
    const filename = formatDockerLogFilename(logContainer.name);
    const blob = new Blob([filteredLogs.lines.join('\n') + '\n'], {
      type: 'text/plain;charset=utf-8',
    });
    const ok = triggerBrowserBlobDownload(blob, filename);
    setStatusNotice(
      ok
        ? `已开始导出日志文件 ${filename}。`
        : '导出日志文件失败，请检查浏览器下载权限。',
    );
  }, [filteredLogs.lines, logContainer, setStatusNotice]);

  return {
    logContainer,
    activeLogContainer,
    logTail,
    setLogTail,
    logTimestamps,
    setLogTimestamps,
    logFollow,
    setLogFollow,
    logQuery,
    setLogQuery,
    liveLogsLoading,
    liveLogsError: liveLogsState.error,
    logTruncated: liveLogsState.truncated,
    logPossibleGap: liveLogsState.possibleGap,
    filteredLogs,
    canExportLogs,
    logOutputRef,
    handleLogsScroll,
    handleCopyLogs,
    handleDownloadLogs,
    handleOpenLogsModal,
    handleCloseLogsModal,
    closeIfMatchingContainer,
    refreshLogs: () => setLogRefreshNonce((prev) => prev + 1),
    resetAllLogsState,
  };
}

export type ContainerLogsModalController = ReturnType<typeof useContainerLogsModal>;

export const ContainerLogsModal: React.FC<{ controller: ContainerLogsModalController }> = ({
  controller,
}) => {
  const {
    logContainer,
    activeLogContainer,
    logTail,
    setLogTail,
    logTimestamps,
    setLogTimestamps,
    logFollow,
    setLogFollow,
    logQuery,
    setLogQuery,
    liveLogsLoading,
    liveLogsError,
    logTruncated,
    logPossibleGap,
    filteredLogs,
    canExportLogs,
    logOutputRef,
    handleLogsScroll,
    handleCopyLogs,
    handleDownloadLogs,
    handleCloseLogsModal,
    refreshLogs,
  } = controller;

  return (
    <HyperGlassModal
      isOpen={logContainer !== null}
      modalId="docker-logs-modal"
      title={logContainer ? `容器实时日志 · ${logContainer.name}` : '容器实时日志'}
      subtitle={logContainer ? `镜像：${logContainer.image}` : undefined}
      size="wide"
      triggerElementId={logContainer ? `docker-logs-btn-${logContainer.name}` : undefined}
      backdropTestId="docker-logs-modal"
      closeAriaLabel="关闭日志弹窗"
      onClose={handleCloseLogsModal}
      footer={({ onRequestClose }) => (
        <button type="button" className="hg-btn" onClick={onRequestClose}>
          关闭
        </button>
      )}
    >
      {logContainer ? (
        <div className="hg-workbench-stack" style={{ gap: 10 }}>
          <div className="hg-wb-toolbar" data-testid="docker-logs-toolbar">
            <SegmentedControl
              role="radiogroup"
              ariaLabel="容器日志显示行数"
              dataTestId="docker-logs-tail-segmented"
              value={logTail}
              onChange={(nextId) => {
                if (nextId === '100' || nextId === '200' || nextId === '500') {
                  setLogTail(nextId);
                }
              }}
              options={DOCKER_LOG_TAIL_OPTIONS}
            />
            <div className="hg-wb-actions">
              <HyperGlassCheckbox
                id="docker-logs-timestamps-checkbox"
                checked={logTimestamps}
                onChange={setLogTimestamps}
                label="时间戳"
                testId="docker-logs-timestamps-toggle"
              />
              <button
                type="button"
                className={`hg-btn hg-btn-sm ${logFollow ? 'hg-btn-primary' : ''}`.trim()}
                aria-pressed={logFollow}
                disabled={
                  liveLogsLoading ||
                  (activeLogContainer !== null &&
                    activeLogContainer.state !== 'running' &&
                    activeLogContainer.state !== 'restarting')
                }
                onClick={() => setLogFollow((prev) => !prev)}
                data-testid="docker-logs-follow-toggle"
              >
                <HyperGlassIcon name={logFollow ? 'pause' : 'play'} size={14} />
                <span>{logFollow ? '停止跟随' : '实时跟随'}</span>
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={liveLogsLoading}
                onClick={refreshLogs}
                data-testid="docker-logs-refresh-btn"
              >
                <HyperGlassIcon name="refresh" size={14} className={liveLogsLoading ? 'hg-spin' : ''} />
                <span>{liveLogsLoading ? '读取中…' : '刷新日志'}</span>
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={!canExportLogs}
                onClick={() => void handleCopyLogs()}
                data-testid="docker-logs-copy-btn"
              >
                <HyperGlassIcon name="copy" size={14} />
                <span>复制</span>
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={!canExportLogs}
                onClick={handleDownloadLogs}
                data-testid="docker-logs-download-btn"
              >
                <HyperGlassIcon name="download-install" size={14} />
                <span>导出 .log</span>
              </button>
            </div>
          </div>
          <div
            className="hg-wb-toolbar"
            style={{ gap: 10 }}
            data-testid="docker-logs-search-bar"
          >
            <div style={{ flex: '1 1 240px', minWidth: 0 }}>
              <input
                type="search"
                className="hg-input"
                value={logQuery}
                onChange={(event) => setLogQuery(event.target.value)}
                placeholder="按关键词筛选日志（不区分大小写）…"
                aria-label="筛选容器日志关键词"
                data-testid="docker-logs-search-input"
              />
            </div>
            <span
              className="hg-tabular-nums"
              style={{ fontSize: 12.5, color: 'var(--text-secondary)', whiteSpace: 'nowrap' }}
              data-testid="docker-logs-match-count"
            >
              {filteredLogs.hasQuery
                ? `匹配 ${filteredLogs.matchCount} / ${filteredLogs.totalCount} 行`
                : `共 ${filteredLogs.totalCount} 行`}
            </span>
          </div>
          {logTruncated ? (
            <div
              role="status"
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 8,
                padding: '8px 12px',
                borderRadius: 10,
                background: 'var(--status-warn-bg)',
                border: '1px solid rgba(217, 119, 6, 0.35)',
                color: 'var(--text-primary)',
                fontSize: 12.5,
              }}
              data-testid="docker-logs-truncated-banner"
            >
              <HyperGlassIcon name="alert-triangle" size={15} />
              <span>单次日志输出超过 64 KiB，较早内容已被截断，当前仅保留末尾部分。</span>
            </div>
          ) : null}
          {logPossibleGap ? (
            <div
              role="status"
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 8,
                padding: '8px 12px',
                borderRadius: 10,
                background: 'var(--status-warn-bg)',
                border: '1px solid rgba(217, 119, 6, 0.35)',
                color: 'var(--text-primary)',
                fontSize: 12.5,
              }}
              data-testid="docker-logs-gap-banner"
            >
              <HyperGlassIcon name="alert-triangle" size={15} />
              <span>
                单次跟随轮询已触及当前 {logTail} 行窗口上限，期间可能存在缺失日志；可调大显示行数或点击“刷新日志”重新同步。
              </span>
            </div>
          ) : null}
          <pre
            ref={logOutputRef}
            onScroll={handleLogsScroll}
            className="hg-recessed-code hg-tabular-nums"
            style={{ maxHeight: '55vh', overflowY: 'auto', margin: 0 }}
            data-testid="docker-logs-output"
          >
            {liveLogsLoading
              ? '正在读取容器实时日志…'
              : liveLogsError !== null
                ? liveLogsError
                : filteredLogs.totalCount === 0
                  ? '(容器暂无日志输出)'
                  : filteredLogs.hasQuery && filteredLogs.matchCount === 0
                    ? `未找到包含“${logQuery.trim()}”的日志行。`
                    : filteredLogs.lines.join('\n')}
          </pre>
        </div>
      ) : null}
    </HyperGlassModal>
  );
};
