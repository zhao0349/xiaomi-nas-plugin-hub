import React from 'react';

export interface SrOnlyProps {
  children: React.ReactNode;
  className?: string;
}

export const SrOnly: React.FC<SrOnlyProps> = ({ children, className }) => (
  <span className={className ? `hg-sr-only ${className}` : 'hg-sr-only'}>
    {children}
  </span>
);
