import React, { useEffect, useRef, useState } from 'react';
import {
  createStatusAnnouncementController,
  DEFAULT_REANNOUNCE_RESET_MS,
  DEFAULT_STATUS_DEBOUNCE_MS,
  type StatusAnnouncementController,
} from '../lib/liveStatusAnnouncement';

export interface LiveStatusRegionProps {
  message: string;
  id?: string;
  className?: string;
  politeness?: 'polite' | 'assertive';
  atomic?: boolean;
  testId?: string;
}

/**
 * Persistently mounted visually hidden status region following WCAG 2.2 SC 4.1.3
 * and Technique ARIA22. Built on the `.hg-sr-only` pattern from SrOnly.tsx.
 */
export const LiveStatusRegion: React.FC<LiveStatusRegionProps> = ({
  message,
  id,
  className,
  politeness = 'polite',
  atomic = true,
  testId,
}) => (
  <div
    id={id}
    className={className ? `hg-sr-only ${className}` : 'hg-sr-only'}
    role="status"
    aria-live={politeness}
    aria-atomic={atomic}
    data-testid={testId}
  >
    {message}
  </div>
);

export interface UseDebouncedStatusAnnouncementOptions {
  delayMs?: number;
  announceKey?: number | string;
  reannounceResetDelayMs?: number;
}

/**
 * Debounces rapid status message updates (default 300ms), remains silent on
 * initial mount, and supports forced re-announcement of identical strings when
 * `announceKey` changes (e.g. repeated manual refresh).
 */
export function useDebouncedStatusAnnouncement(
  message: string,
  options: UseDebouncedStatusAnnouncementOptions = {},
): string {
  const {
    delayMs = DEFAULT_STATUS_DEBOUNCE_MS,
    announceKey,
    reannounceResetDelayMs = DEFAULT_REANNOUNCE_RESET_MS,
  } = options;
  const [announcement, setAnnouncement] = useState('');
  const controllerRef = useRef<StatusAnnouncementController | null>(null);
  const prevAnnounceKeyRef = useRef<number | string | undefined>(announceKey);

  useEffect(() => {
    const controller = createStatusAnnouncementController({
      defaultDelayMs: delayMs,
      reannounceResetDelayMs,
      onChange: setAnnouncement,
    });
    controllerRef.current = controller;
    controller.update(message, { delayMs: 0, force: false });
    prevAnnounceKeyRef.current = announceKey;
    return () => {
      controller.dispose();
      if (controllerRef.current === controller) {
        controllerRef.current = null;
      }
    };
    // Initialize once per mount so delay/message updates preserve history.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const controller = controllerRef.current;
    if (!controller) {
      return;
    }
    const force = announceKey !== prevAnnounceKeyRef.current;
    prevAnnounceKeyRef.current = announceKey;
    controller.update(message, { delayMs, force });
  }, [message, delayMs, announceKey]);

  return announcement;
}
