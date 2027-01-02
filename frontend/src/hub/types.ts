import type React from 'react';
import type { LanPasswordView } from '../components/LanPasswordPage';
import type { CatalogPackage, PluginCleanMode } from '../lib/pluginCardState';

export type HubModalPayload =
  | { kind: 'uninstall'; pkg: CatalogPackage }
  | { kind: 'clean-data'; pkg: CatalogPackage }
  | { kind: 'info'; pkg: CatalogPackage }
  | { kind: 'diagnostics' };

export interface PendingHubOpMeta {
  pluginName: string;
  cleanMode?: PluginCleanMode;
  projectionEnabled?: boolean;
}

export interface HubStoreScreenProps {
  hubPrefix: string;
  view: 'checking' | 'market' | LanPasswordView;
  setView: React.Dispatch<React.SetStateAction<'checking' | 'market' | LanPasswordView>>;
  authError: string | null;
  setAuthError: React.Dispatch<React.SetStateAction<string | null>>;
  sessionToken: string;
  sessionTokenRef: React.RefObject<string>;
  csrfTokenRef: React.RefObject<string>;
  buildAuthedHeaders: (includeJson?: boolean, includeCsrf?: boolean) => Record<string, string>;
  acceptSession: (newSession: string, newCsrf: string) => void;
  clearAuthSession: (message?: string) => void;
  registerAuthCleanup: (fn: () => void) => void;
}

export function readMetaContent(name: string): string {
  if (typeof document === 'undefined') {
    return '';
  }
  const meta = document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`);
  const content = meta?.content?.trim() ?? '';
  if (
    content === '__CSRF_TOKEN__' ||
    content === '__SESSION_TOKEN__' ||
    content === '__COMMUNITY_BASE_PATH__'
  ) {
    return '';
  }
  return content;
}

export function getStorageKey(kind: 'session' | 'csrf', hubPrefix: string): string {
  return `hg_${kind}:${hubPrefix || '/'}`;
}

export function readInitialToken(metaName: string, kind: 'session' | 'csrf', hubPrefix: string): string {
  const fromMeta = readMetaContent(metaName);
  if (fromMeta) {
    return fromMeta;
  }
  if (typeof window !== 'undefined') {
    try {
      return window.sessionStorage.getItem(getStorageKey(kind, hubPrefix))?.trim() ?? '';
    } catch {
      return '';
    }
  }
  return '';
}
