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

type CanonicalHyperGlassIconName =
  | NavigationIconName
  | HardwarePluginIconName
  | WorkbenchMediaIconName;

const CANONICAL_ICON_REGISTRY: Record<CanonicalHyperGlassIconName, IconPathRenderer> = {
  ...NAVIGATION_ICONS,
  ...HARDWARE_PLUGIN_ICONS,
  ...WORKBENCH_MEDIA_ICONS,
};

const ICON_ALIAS_REGISTRY = {
  'webdav-lock': CANONICAL_ICON_REGISTRY['external-lock'],
  'pc-sync': CANONICAL_ICON_REGISTRY['theme-auto'],
  'standby-moon': CANONICAL_ICON_REGISTRY['theme-moon'],
  'cpu-chip': CANONICAL_ICON_REGISTRY['plugin-monitoring'],
  'volume-disk': CANONICAL_ICON_REGISTRY['storage-pool'],
  'network-virtual': CANONICAL_ICON_REGISTRY['net-duplex'],
  'drive-smart': CANONICAL_ICON_REGISTRY['disk-io'],
  'ups-bolt': CANONICAL_ICON_REGISTRY['ups-power'],
  'docker-box': CANONICAL_ICON_REGISTRY['plugin-container'],
  'torrent-file': CANONICAL_ICON_REGISTRY['plugin-download'],
  'folder': CANONICAL_ICON_REGISTRY['plugin-files'],
  'cloud-key': CANONICAL_ICON_REGISTRY['settings-gear'],
  'camera-video': CANONICAL_ICON_REGISTRY['plugin-media'],
} satisfies Record<string, IconPathRenderer>;

export type HyperGlassIconAliasName = keyof typeof ICON_ALIAS_REGISTRY;

export type HyperGlassIconName = CanonicalHyperGlassIconName | HyperGlassIconAliasName;

const ICON_REGISTRY: Record<HyperGlassIconName, IconPathRenderer> = {
  ...CANONICAL_ICON_REGISTRY,
  ...ICON_ALIAS_REGISTRY,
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
