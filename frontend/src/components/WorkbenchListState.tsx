import React from 'react';
import { HyperGlassIcon } from './HyperGlassIcon';

export interface WorkbenchListStateProps {
  isLoading: boolean;
  isLoaded: boolean;
  isEmpty: boolean;
  loadingText: string;
  errorText: string;
  emptyText: string;
  testId?: string;
  children?: React.ReactNode;
}

export const WorkbenchListState: React.FC<WorkbenchListStateProps> = ({
  isLoading,
  isLoaded,
  isEmpty,
  loadingText,
  errorText,
  emptyText,
  testId,
  children,
}) => {
  if (!isEmpty) {
    return <>{children ?? null}</>;
  }

  if (isLoading) {
    return (
      <div
        className="hg-modal-info-box"
        role="status"
        aria-busy="true"
        data-testid={testId}
        style={{ display: 'flex', alignItems: 'center', gap: 8 }}
      >
        <span style={{ display: 'inline-flex', flexShrink: 0 }}>
          <HyperGlassIcon name="refresh" size={14} className="hg-spin" />
        </span>
        <span>{loadingText}</span>
      </div>
    );
  }

  if (!isLoaded) {
    return (
      <div className="hg-modal-info-box" data-testid={testId}>
        {errorText}
      </div>
    );
  }

  return (
    <div className="hg-modal-info-box" data-testid={testId}>
      {emptyText}
    </div>
  );
};
