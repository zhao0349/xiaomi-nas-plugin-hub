export type WebAppOpenMode = 'proxy_direct' | 'proxy_rewrite_base' | 'redirect';
export type WebAppScheme = 'http' | 'https';

export interface WebAppTarget {
  host?: '127.0.0.1';
  scheme: WebAppScheme;
  port: number;
  entryPath: string;
  tlsInsecure: boolean;
}

export interface WebAppContainerRef {
  name: string;
  image: string;
  composeProject: string | null;
}

export interface WebAppCardItem {
  id: number;
  key: string;
  name: string;
  summary: string;
  target: WebAppTarget;
  openMode: WebAppOpenMode;
  sendForwardedPrefix: boolean;
  autoRedirectOnLan: boolean;
  container: WebAppContainerRef | null;
  iconVersion: number;
  pinned: boolean;
  iconUrl: string;
  nativeProjectionUrl: string | null;
  lanProxyPreviewUrl: string | null;
  createdAt: number;
  updatedAt: number;
}

export interface DockerWebCandidate {
  containerId: string;
  name: string;
  image: string;
  state: string;
  status: string;
  networkMode: string;
  composeProject: string | null;
  composeService: string | null;
  ports: number[];
  suggestedPort: number | null;
  suggestedScheme: WebAppScheme;
  suggestedEntryPath: string;
  suggestedOpenMode: WebAppOpenMode;
  suggestedTlsInsecure: boolean;
  suggestedSendForwardedPrefix: boolean;
  presetId: string | null;
  presetLabel: string | null;
  presetNote: string | null;
  alreadyLinkedKey: string | null;
}

export interface WebAppPreset {
  id: string;
  label: string;
  scheme: WebAppScheme;
  defaultPort: number;
  entryPath: string;
  tlsInsecure: boolean;
  recommendedMode: WebAppOpenMode;
  sendForwardedPrefix: boolean;
  summary: string;
  note: string;
}

export interface WebAppProbeResult {
  reachable: boolean;
  statusCode: number | null;
  finalPath: string | null;
  latencyMs: number;
  contentType: string | null;
  truncated: boolean;
  redirectBlocked: boolean;
  title: string | null;
  baseHref: string | null;
  heuristicSignals: string[];
  recommendedMode: WebAppOpenMode;
  reason: string;
  favicon: { mimeType: string; dataBase64: string } | null;
  error?: string;
}

export interface WebAppFormDraft {
  name: string;
  summary: string;
  scheme: WebAppScheme;
  port: string;
  entryPath: string;
  tlsInsecure: boolean;
  openMode: WebAppOpenMode;
  sendForwardedPrefix: boolean;
  autoRedirectOnLan: boolean;
  pinned: boolean;
  container: WebAppContainerRef | null;
  presetId: string | null;
  iconPngBase64: string | null;
  resetIcon: boolean;
}

export const WEB_APP_MAX_ICON_BYTES = 512 * 1024;
export const WEB_APP_ICON_CANVAS_SIZE = 256;

const ENTRY_PATH_REGEX = /^\/[A-Za-z0-9._~/-]{0,127}$/;
// eslint-disable-next-line no-control-regex -- reject ASCII control characters in web app fields
const CONTROL_CHAR_REGEX = /[\u0000-\u001f\u007f]/;

export function createEmptyWebAppDraft(): WebAppFormDraft {
  return {
    name: '',
    summary: '',
    scheme: 'http',
    port: '',
    entryPath: '/',
    tlsInsecure: false,
    openMode: 'proxy_direct',
    sendForwardedPrefix: false,
    autoRedirectOnLan: true,
    pinned: true,
    container: null,
    presetId: null,
    iconPngBase64: null,
    resetIcon: false,
  };
}

export function draftFromWebAppCard(card: WebAppCardItem): WebAppFormDraft {
  return {
    name: card.name,
    summary: card.summary || '',
    scheme: card.target.scheme,
    port: String(card.target.port),
    entryPath: card.target.entryPath || '/',
    tlsInsecure: Boolean(card.target.tlsInsecure),
    openMode: card.openMode,
    sendForwardedPrefix: Boolean(card.sendForwardedPrefix),
    autoRedirectOnLan: Boolean(card.autoRedirectOnLan),
    pinned: Boolean(card.pinned),
    container: card.container ? { ...card.container } : null,
    presetId: null,
    iconPngBase64: null,
    resetIcon: false,
  };
}

export function normalizeEntryPathInput(raw: string): string {
  const cleaned = String(raw ?? '').trim();
  if (!cleaned) {
    return '/';
  }
  if (CONTROL_CHAR_REGEX.test(cleaned) || cleaned.includes('\\') || cleaned.includes('//')) {
    return '';
  }
  const withLeadingSlash = cleaned.startsWith('/') ? cleaned : `/${cleaned}`;
  if (withLeadingSlash.length > 128 || !ENTRY_PATH_REGEX.test(withLeadingSlash)) {
    return '';
  }
  const segments = withLeadingSlash.split('/').filter(Boolean);
  if (segments.some((seg) => seg === '.' || seg === '..')) {
    return '';
  }
  return withLeadingSlash;
}

export function applyCandidateToDraft(
  prev: WebAppFormDraft,
  candidate: DockerWebCandidate,
  presets: readonly WebAppPreset[] = [],
): WebAppFormDraft {
  const matchedPreset = candidate.presetId
    ? presets.find((p) => p.id === candidate.presetId)
    : undefined;
  const fallbackName = candidate.presetLabel || candidate.name.replace(/^\/+/, '');
  return {
    ...prev,
    name: fallbackName.slice(0, 40),
    summary: matchedPreset ? matchedPreset.summary.slice(0, 120) : '',
    scheme: candidate.suggestedScheme,
    port: candidate.suggestedPort !== null ? String(candidate.suggestedPort) : '',
    entryPath: candidate.suggestedEntryPath || '/',
    tlsInsecure: candidate.suggestedScheme === 'https' ? candidate.suggestedTlsInsecure : false,
    openMode: candidate.suggestedOpenMode,
    sendForwardedPrefix: candidate.suggestedSendForwardedPrefix,
    autoRedirectOnLan: true,
    container: {
      name: candidate.name.slice(0, 128),
      image: candidate.image.slice(0, 200),
      composeProject: candidate.composeProject ? candidate.composeProject.slice(0, 128) : null,
    },
    presetId: candidate.presetId,
    iconPngBase64: null,
    resetIcon: false,
  };
}

export function applyPresetToDraft(
  prev: WebAppFormDraft,
  preset: WebAppPreset,
): WebAppFormDraft {
  return {
    ...prev,
    name: preset.label.slice(0, 40),
    summary: preset.summary.slice(0, 120),
    scheme: preset.scheme,
    port: String(preset.defaultPort),
    entryPath: preset.entryPath || '/',
    tlsInsecure: preset.scheme === 'https' ? preset.tlsInsecure : false,
    openMode: preset.recommendedMode,
    sendForwardedPrefix: preset.sendForwardedPrefix,
    autoRedirectOnLan: true,
    container: null,
    presetId: preset.id,
    iconPngBase64: null,
    resetIcon: false,
  };
}

export function applyProbeToDraft(
  prev: WebAppFormDraft,
  probe: WebAppProbeResult,
  opts: { overwriteName?: boolean; overwriteMode?: boolean } = {},
): WebAppFormDraft {
  const next = { ...prev };
  if (probe.title && (opts.overwriteName || !prev.name.trim())) {
    next.name = probe.title.trim().slice(0, 40);
  }
  if (opts.overwriteMode) {
    next.openMode = probe.recommendedMode;
  }
  return next;
}

export type WebAppValidationField = 'name' | 'summary' | 'port' | 'entryPath' | 'scheme' | 'openMode';

export interface WebAppDraftValidationIssue {
  field: WebAppValidationField;
  message: string;
}

export function validateWebAppDraftDetails(
  draft: WebAppFormDraft,
  reservedPorts: readonly number[] = [],
): WebAppDraftValidationIssue | null {
  const trimmedName = draft.name.trim();
  if (!trimmedName || trimmedName.length > 40 || CONTROL_CHAR_REGEX.test(trimmedName)) {
    return { field: 'name', message: '应用名称须为 1–40 个非控制字符。' };
  }
  const trimmedSummary = draft.summary.trim();
  if (trimmedSummary.length > 120 || CONTROL_CHAR_REGEX.test(trimmedSummary)) {
    return { field: 'summary', message: '简介说明不能超过 120 个字符，且不能包含控制字符。' };
  }
  if (draft.scheme !== 'http' && draft.scheme !== 'https') {
    return { field: 'scheme', message: '目标协议仅支持 HTTP 或 HTTPS。' };
  }
  const portText = draft.port.trim();
  if (!/^\d+$/.test(portText)) {
    return { field: 'port', message: '请输入 1024–65535 之间的本地端口。' };
  }
  const portNum = Number(portText);
  if (!Number.isInteger(portNum) || portNum < 1024 || portNum > 65535) {
    return { field: 'port', message: '目标端口必须是 1024 到 65535 之间的整数。' };
  }
  if (reservedPorts.includes(portNum)) {
    return {
      field: 'port',
      message: `端口 ${portNum} 已被系统或托管插件保留占用，请更换其它端口。`,
    };
  }
  const normalizedPath = normalizeEntryPathInput(draft.entryPath);
  if (!normalizedPath) {
    return {
      field: 'entryPath',
      message: '入口路径无效（须以 / 开头、不含 .. 与控制字符，且不超过 128 字符）。',
    };
  }
  if (
    draft.openMode !== 'proxy_direct' &&
    draft.openMode !== 'proxy_rewrite_base' &&
    draft.openMode !== 'redirect'
  ) {
    return { field: 'openMode', message: '接入模式无效。' };
  }
  return null;
}

export function validateWebAppDraft(
  draft: WebAppFormDraft,
  reservedPorts: readonly number[] = [],
): string | null {
  return validateWebAppDraftDetails(draft, reservedPorts)?.message ?? null;
}

export function buildWebAppMutationPayload(
  draft: WebAppFormDraft,
  editingKey?: string,
): Record<string, unknown> {
  const portNum = Number(draft.port.trim());
  const normalizedPath = normalizeEntryPathInput(draft.entryPath) || '/';
  const payload: Record<string, unknown> = {
    name: draft.name.trim(),
    summary: draft.summary.trim(),
    target: {
      scheme: draft.scheme,
      port: portNum,
      entryPath: normalizedPath,
      tlsInsecure: draft.scheme === 'https' ? Boolean(draft.tlsInsecure) : false,
    },
    openMode: draft.openMode,
    sendForwardedPrefix: Boolean(draft.sendForwardedPrefix),
    autoRedirectOnLan: Boolean(draft.autoRedirectOnLan),
    pinned: Boolean(draft.pinned),
    container: draft.container
      ? {
          name: draft.container.name,
          image: draft.container.image,
          composeProject: draft.container.composeProject ?? null,
        }
      : null,
  };
  if (editingKey) {
    payload.key = editingKey;
    if (draft.resetIcon && !draft.iconPngBase64) {
      payload.resetIcon = true;
    }
  }
  if (draft.iconPngBase64) {
    payload.iconPngBase64 = draft.iconPngBase64;
  }
  return payload;
}

export function isLocalLanHostname(hostname: string): boolean {
  const clean = String(hostname ?? '').trim().toLowerCase().replace(/^\[|\]$/g, '');
  if (!clean) {
    return false;
  }
  if (clean === 'localhost' || clean === '0.0.0.0' || clean === '::1') {
    return false;
  }
  if (clean === '127.0.0.1' || clean.startsWith('127.')) {
    return false;
  }
  return true;
}

export function buildLanDirectUrl(
  card: Pick<WebAppCardItem, 'target'>,
  currentHostname: string,
): string | null {
  if (!isLocalLanHostname(currentHostname)) {
    return null;
  }
  const cleanHost = currentHostname.trim().replace(/^\[|\]$/g, '');
  const formattedHost = cleanHost.includes(':') ? `[${cleanHost}]` : cleanHost;
  const entryPath = normalizeEntryPathInput(card.target.entryPath) || '/';
  return `${card.target.scheme}://${formattedHost}:${card.target.port}${entryPath}`;
}

export function formatOpenModeLabel(mode: WebAppOpenMode): string {
  switch (mode) {
    case 'proxy_direct':
      return '标准反代';
    case 'proxy_rewrite_base':
      return '重写 <base> 反代';
    case 'redirect':
      return '局域网引导';
  }
}

export function isProxyOpenMode(mode: WebAppOpenMode): boolean {
  return mode === 'proxy_direct' || mode === 'proxy_rewrite_base';
}

export function filterWebAppCards(
  apps: ReadonlyArray<WebAppCardItem>,
  searchQuery: string,
): WebAppCardItem[] {
  const normalizedQuery = searchQuery.trim().toLowerCase();
  if (!normalizedQuery) {
    return [...apps];
  }
  return apps.filter((app) => {
    if (app.name.toLowerCase().includes(normalizedQuery)) {
      return true;
    }
    if (app.key.toLowerCase().includes(normalizedQuery)) {
      return true;
    }
    if ((app.summary || '').toLowerCase().includes(normalizedQuery)) {
      return true;
    }
    if (app.container?.name && app.container.name.toLowerCase().includes(normalizedQuery)) {
      return true;
    }
    if (String(app.target.port).includes(normalizedQuery)) {
      return true;
    }
    return false;
  });
}

export type MarketEmptyDisplayState = 'none' | 'loading' | 'empty';

export function resolveMarketEmptyDisplayState(params: {
  catalogLoading: boolean;
  webAppsLoading: boolean;
  filteredPluginCount: number;
  filteredWebAppCount: number;
  hasActiveSearch: boolean;
}): MarketEmptyDisplayState {
  if (params.filteredPluginCount > 0) {
    return 'none';
  }
  if (params.hasActiveSearch && params.filteredWebAppCount > 0) {
    return 'none';
  }
  if (params.hasActiveSearch && (params.catalogLoading || params.webAppsLoading)) {
    return 'loading';
  }
  return 'empty';
}

export function formatWebAppSectionSubCopy(params: {
  hasActiveSearch: boolean;
  matchedCount: number;
  totalCount?: number;
  loading: boolean;
}): string {
  if (params.hasActiveSearch) {
    if (params.matchedCount > 0) {
      return typeof params.totalCount === 'number' && params.totalCount > params.matchedCount
        ? `已匹配 ${params.matchedCount} / ${params.totalCount} 个自定义 Web 应用`
        : `已匹配 ${params.matchedCount} 个自定义 Web 应用`;
    }
    return params.loading
      ? '正在读取已保存的自定义 Web 应用卡片…'
      : '当前搜索下暂无匹配的自定义 Web 应用';
  }
  if (params.matchedCount > 0) {
    return `已配置 ${params.matchedCount} 个入口，可按需固定到小米原生桌面`;
  }
  return params.loading
    ? '正在读取已保存的自定义 Web 应用卡片…'
    : '将宿主机第三方 Docker 或本地 Web 服务一键投射到小米原生桌面';
}
function estimateBase64DecodedLength(b64: string): number {
  const padding = b64.endsWith('==') ? 2 : b64.endsWith('=') ? 1 : 0;
  return Math.floor((b64.length * 3) / 4) - padding;
}

const SAFE_FAVICON_MIME_REGEX = /^image\/(png|jpeg|jpg|webp|svg\+xml|x-icon|vnd\.microsoft\.icon)$/i;

async function normalizeImageDataUrlToPng256Base64(dataUrl: string): Promise<string> {
  if (typeof document === 'undefined') {
    throw new Error('当前运行环境不支持浏览器图像裁剪。');
  }
  const img = await new Promise<HTMLImageElement>((resolve, reject) => {
    const el = new Image();
    el.onload = () => resolve(el);
    el.onerror = () => reject(new Error('无法解码所选图标文件，请尝试 PNG、JPG、WebP 或 SVG 格式。'));
    el.src = dataUrl;
  });
  const width = img.naturalWidth || img.width || WEB_APP_ICON_CANVAS_SIZE;
  const height = img.naturalHeight || img.height || WEB_APP_ICON_CANVAS_SIZE;
  const canvas = document.createElement('canvas');
  canvas.width = WEB_APP_ICON_CANVAS_SIZE;
  canvas.height = WEB_APP_ICON_CANVAS_SIZE;
  const ctx = canvas.getContext('2d');
  if (!ctx) {
    throw new Error('浏览器不支持 Canvas 2D 图标处理。');
  }
  ctx.clearRect(0, 0, WEB_APP_ICON_CANVAS_SIZE, WEB_APP_ICON_CANVAS_SIZE);
  const scale = Math.min(
    WEB_APP_ICON_CANVAS_SIZE / Math.max(1, width),
    WEB_APP_ICON_CANVAS_SIZE / Math.max(1, height),
  );
  const drawW = Math.round(width * scale);
  const drawH = Math.round(height * scale);
  const offsetX = Math.floor((WEB_APP_ICON_CANVAS_SIZE - drawW) / 2);
  const offsetY = Math.floor((WEB_APP_ICON_CANVAS_SIZE - drawH) / 2);
  ctx.drawImage(img, offsetX, offsetY, drawW, drawH);

  const outDataUrl = canvas.toDataURL('image/png');
  const commaIdx = outDataUrl.indexOf(',');
  if (commaIdx < 0 || !outDataUrl.slice(0, commaIdx).startsWith('data:image/png;base64')) {
    throw new Error('生成 256×256 PNG 图标失败。');
  }
  const base64 = outDataUrl.slice(commaIdx + 1);
  if (estimateBase64DecodedLength(base64) > WEB_APP_MAX_ICON_BYTES) {
    throw new Error('压缩后的 PNG 图标仍超过 512 KiB 上限，请换用更简洁的图标图片。');
  }
  return base64;
}

export async function normalizeImageBlobToPng256Base64(input: Blob | File): Promise<string> {
  if (typeof FileReader === 'undefined') {
    throw new Error('当前运行环境不支持文件读取。');
  }
  if (input.size > 4 * 1024 * 1024) {
    throw new Error('图标原始文件不能超过 4 MiB。');
  }
  const dataUrl = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === 'string' && reader.result.startsWith('data:image/')) {
        resolve(reader.result);
      } else {
        reject(new Error('仅支持图片格式图标文件。'));
      }
    };
    reader.onerror = () => reject(new Error('读取图标文件失败。'));
    reader.readAsDataURL(input);
  });
  return normalizeImageDataUrlToPng256Base64(dataUrl);
}

export async function normalizeFaviconToPng256Base64(
  mimeType: string,
  dataBase64: string,
): Promise<string> {
  const cleanMime = String(mimeType || 'image/png').split(';', 1)[0].trim().toLowerCase();
  if (!SAFE_FAVICON_MIME_REGEX.test(cleanMime)) {
    throw new Error('不支持的站点 Favicon 图像类型。');
  }
  const cleanB64 = dataBase64.replace(/\s+/g, '');
  if (!cleanB64) {
    throw new Error('站点 Favicon 内容为空。');
  }
  return normalizeImageDataUrlToPng256Base64(`data:${cleanMime};base64,${cleanB64}`);
}
