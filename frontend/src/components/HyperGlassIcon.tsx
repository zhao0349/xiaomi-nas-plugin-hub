import React from 'react';
import {
  HARDWARE_PLUGIN_ICONS,
  type HardwarePluginIconName,
} from './icons/hardwarePluginIcons';
import { NAVIGATION_ICONS, type NavigationIconName } from './icons/navigationIcons';
import type { IconPathRenderer } from './icons/types';
import {
  WORKBENCH_MEDIA_ICONS,
  type WorkbenchMediaIconName,
} from './icons/workbenchMediaIcons';

export type HyperGlassIconName =
  | NavigationIconName
  | HardwarePluginIconName
  | WorkbenchMediaIconName;

const ICON_REGISTRY: Record<HyperGlassIconName, IconPathRenderer> = {
  ...NAVIGATION_ICONS,
  ...HARDWARE_PLUGIN_ICONS,
  ...WORKBENCH_MEDIA_ICONS,
};

export interface HyperGlassIconProps {
  name: HyperGlassIconName;
  size?: number;
  className?: string;
}

export const HyperGlassIcon: React.FC<HyperGlassIconProps> = ({
  name,
  size = 18,
  className = '',
}) => {
  const toneOpacity = 'var(--svg-duotone-opacity, 0.16)';
  const renderIcon = ICON_REGISTRY[name];

  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.75}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      aria-hidden="true"
    >
      {renderIcon(toneOpacity)}
    </svg>
  );
};
