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
      target.focus();
      target.scrollIntoView?.({ block: 'start' });
    }
  };

  return (
    <a href={`#${targetId}`} className="hg-skip-link" onClick={handleClick}>
      {label}
    </a>
  );
};
