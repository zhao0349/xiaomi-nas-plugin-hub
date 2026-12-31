import React from 'react';

export interface SkipLinkProps {
  targetId?: string;
  label?: string;
}

export const SkipLink: React.FC<SkipLinkProps> = ({
  targetId = 'main-content',
  label = '跳转到主内容',
}) => {
  const handleClick = (event: React.MouseEvent<HTMLAnchorElement>) => {
    event.preventDefault();
    const root = event.currentTarget.getRootNode();
    let target: HTMLElement | null = null;
    if (root instanceof Document || root instanceof ShadowRoot) {
      target = root.getElementById(targetId);
    }
    if (!target && typeof document !== 'undefined') {
      target = document.getElementById(targetId);
    }
    if (target) {
      target.focus({ preventScroll: true });
      const scrollContainer = target.closest<HTMLElement>('[data-hg-scroll-container="true"]');
      const topbar =
        root instanceof Document || root instanceof ShadowRoot
          ? root.querySelector<HTMLElement>('.hg-topbar')
          : null;
      const targetRect = target.getBoundingClientRect?.();
      const containerRect = scrollContainer?.getBoundingClientRect?.();
      const topbarRect = topbar?.getBoundingClientRect?.();
      const visibleTop = Math.max(
        containerRect ? containerRect.top : 0,
        topbarRect ? topbarRect.bottom : 0,
      );
      const visibleBottom = containerRect
        ? containerRect.bottom
        : typeof window !== 'undefined'
          ? window.innerHeight
          : 0;
      const needsScroll =
        !targetRect ||
        targetRect.top < visibleTop - 1 ||
        (visibleBottom > 0 && targetRect.top >= visibleBottom);
      if (needsScroll) {
        target.scrollIntoView?.({ block: 'start' });
      }
    }
  };

  return (
    <a href={`#${targetId}`} className="hg-skip-link" onClick={handleClick}>
      {label}
    </a>
  );
};
