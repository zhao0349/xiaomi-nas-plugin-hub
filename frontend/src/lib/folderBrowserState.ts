export interface FolderBreadcrumbItem {
  label: string;
  path: string;
}

export interface FolderChildEntry {
  name: string;
  path: string;
}

const NAS_POOL_ROOT_RE = /^(\/nas\/pool\d+\/[^/]+\/data)(?:\/|$)/;

/**
 * Normalizes redundant trailing slashes without trimming spaces inside directory names,
 * so folders with intentional leading/trailing whitespace remain uniquely addressable.
 */
export function normalizeDirectoryPath(rawPath: string): string {
  const raw = String(rawPath ?? '');
  if (!raw) {
    return '';
  }
  if (raw === '/') {
    return '/';
  }
  const collapsed = raw.replace(/\/{2,}/g, '/');
  if (collapsed.length > 1 && collapsed.endsWith('/')) {
    return collapsed.replace(/\/+$/, '') || '/';
  }
  return collapsed;
}

export function inferStorageRootPath(
  directories: readonly string[],
  initialPath: string,
  explicitRootPath?: string,
): string {
  if (explicitRootPath) {
    const cleanExplicit = normalizeDirectoryPath(explicitRootPath);
    if (cleanExplicit) {
      return cleanExplicit;
    }
  }

  const candidates = [...directories, initialPath]
    .map((p) => normalizeDirectoryPath(p))
    .filter((p) => p.length > 0);

  for (const candidate of candidates) {
    const nasMatch = candidate.match(NAS_POOL_ROOT_RE);
    if (nasMatch) {
      return nasMatch[1];
    }
  }

  if (candidates.length === 0) {
    return '';
  }

  if (candidates.includes('/')) {
    return '/';
  }

  // Generic POSIX paths: if directories sit directly under top-level segments like /Backup/Photos, anchor at '/'
  const roots = new Set(
    candidates.map((p) => {
      if (!p.startsWith('/')) {
        return '';
      }
      const secondSlash = p.indexOf('/', 1);
      return secondSlash === -1 ? p : p.slice(0, secondSlash);
    }),
  );
  if (roots.size > 1) {
    return '/';
  }
  const singlePrefix = Array.from(roots)[0];
  if (singlePrefix && candidates.every((p) => p === singlePrefix || p.startsWith(`${singlePrefix}/`))) {
    // Check if an immediate subpath like /data/share is the common root
    const sorted = [...candidates].sort((a, b) => a.length - b.length);
    const shortest = sorted[0];
    if (candidates.every((p) => p === shortest || p.startsWith(`${shortest}/`))) {
      return shortest;
    }
    return '/';
  }
  return '/';
}

export function getParentDirectoryPath(currentPath: string, rootPath: string): string | null {
  const curr = normalizeDirectoryPath(currentPath);
  const root = normalizeDirectoryPath(rootPath);
  if (!curr) {
    return null;
  }
  if (root && curr === root) {
    return null;
  }
  if (curr === '/') {
    return null;
  }
  const lastSlash = curr.lastIndexOf('/');
  if (lastSlash <= 0) {
    return root === '/' || !root ? '/' : null;
  }
  const parent = curr.slice(0, lastSlash);
  if (root && root !== '/' && !parent.startsWith(root)) {
    return root;
  }
  return parent || '/';
}

export function parseDirectoryBreadcrumbs(
  currentPath: string,
  rootPath: string,
): FolderBreadcrumbItem[] {
  const curr = normalizeDirectoryPath(currentPath);
  const root = normalizeDirectoryPath(rootPath);
  if (!curr) {
    return [];
  }

  if (!root || (root !== '/' && curr !== root && !curr.startsWith(`${root}/`))) {
    const parts = curr.split('/').filter((part) => part.length > 0);
    if (parts.length === 0) {
      return [{ label: '根目录', path: '/' }];
    }
    const items: FolderBreadcrumbItem[] = [{ label: '根目录', path: '/' }];
    let acc = '';
    for (const part of parts) {
      acc += `/${part}`;
      items.push({ label: part, path: acc });
    }
    return items;
  }

  const crumbs: FolderBreadcrumbItem[] = [
    {
      label: root === '/' ? '根目录' : root,
      path: root,
    },
  ];
  if (curr === root) {
    return crumbs;
  }
  const rel = root === '/' ? curr.slice(1) : curr.slice(root.length + 1);
  const segments = rel.split('/').filter((seg) => seg.length > 0);
  let acc = root === '/' ? '' : root;
  for (const segment of segments) {
    acc += `/${segment}`;
    crumbs.push({
      label: segment,
      path: acc,
    });
  }
  return crumbs;
}

/**
 * Derives ONLY immediate 1-level subdirectories beneath `currentPath`.
 * Never dumps flattened ancestor/sibling paths into a single list.
 */
export function deriveImmediateChildDirectories(
  currentPath: string,
  allDirectories: readonly string[],
): FolderChildEntry[] {
  const curr = normalizeDirectoryPath(currentPath);
  if (!curr) {
    return [];
  }
  const prefix = curr === '/' ? '/' : `${curr}/`;
  const childrenByPath = new Map<string, FolderChildEntry>();

  for (const rawDir of allDirectories) {
    const dir = normalizeDirectoryPath(rawDir);
    if (!dir || dir === curr || !dir.startsWith(prefix)) {
      continue;
    }
    const remainder = dir.slice(prefix.length);
    if (!remainder) {
      continue;
    }
    const slashIdx = remainder.indexOf('/');
    const childName = slashIdx === -1 ? remainder : remainder.slice(0, slashIdx);
    if (!childName) {
      continue;
    }
    const childPath = curr === '/' ? `/${childName}` : `${curr}/${childName}`;
    if (!childrenByPath.has(childPath)) {
      childrenByPath.set(childPath, { name: childName, path: childPath });
    }
  }

  return Array.from(childrenByPath.values()).sort((a, b) =>
    a.name.localeCompare(b.name, 'zh-CN', { numeric: true }),
  );
}

export const EMPTY_NAS_DIRECTORIES: readonly string[] = [] as const;
export const MAX_SUBFOLDER_NAME_CHARS = 120;
export const MAX_SUBFOLDER_NAME_UTF8_BYTES = 255;

const RESERVED_INTERNAL_DIR_NAMES = new Set([
  '.xiaomi-pcbackup-staging',
  '.xiaomi-plugin-hub-staging',
]);

const WINDOWS_RESERVED_DEVICE_NAMES = new Set([
  'CON',
  'PRN',
  'AUX',
  'NUL',
  ...Array.from({ length: 10 }, (_, idx) => `COM${idx}`),
  ...Array.from({ length: 10 }, (_, idx) => `LPT${idx}`),
  'COM¹',
  'COM²',
  'COM³',
  'LPT¹',
  'LPT²',
  'LPT³',
]);

const WINDOWS_FORBIDDEN_NAME_CHARS_RE = /[<>:"|?*]/;
const FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE =
  // eslint-disable-next-line no-control-regex -- reject ASCII control and invisible characters in names
  /[\x00-\x1f\x7f-\x9f\u00ad\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]/;
const SUBFOLDER_UTF8_ENCODER = new TextEncoder();

export interface CreateSubfolderValidationResult {
  valid: boolean;
  nextPath: string | null;
  error: string | null;
  isLiveError: boolean;
  code?: 'INVALID_SUBFOLDER_NAME' | 'RESERVED_INTERNAL_DIR_DENIED' | 'SUBFOLDER_CASE_CONFLICT';
}

export function validateCreateSubfolderInput(
  currentPath: string,
  customSubfolder: string,
  existingSiblings?: readonly string[],
): CreateSubfolderValidationResult {
  if (customSubfolder === '') {
    return { valid: false, nextPath: null, error: null, isLiveError: false };
  }
  if (!customSubfolder.trim()) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能为空或仅包含空白字符',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (!currentPath || !currentPath.trim()) {
    return {
      valid: false,
      nextPath: null,
      error: '请先选择父级目录后再新建子目录',
      isLiveError: false,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (RESERVED_INTERNAL_DIR_NAMES.has(customSubfolder)) {
    return {
      valid: false,
      nextPath: null,
      error: '禁止创建受保护的插件内部暂存目录',
      isLiveError: true,
      code: 'RESERVED_INTERNAL_DIR_DENIED',
    };
  }
  if (customSubfolder.includes('/') || customSubfolder.includes('\\')) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能包含路径分隔符（/ 或 \\）',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE.test(customSubfolder)) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能包含控制字符或不可见特殊字符',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (WINDOWS_FORBIDDEN_NAME_CHARS_RE.test(customSubfolder)) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能包含 Windows 非法字符（< > : " | ? *）',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (customSubfolder === '.' || customSubfolder === '..') {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能为 . 或 ..',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (customSubfolder.startsWith('.')) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能以点号（.）开头创建隐藏目录',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (/^\s/.test(customSubfolder)) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能以空格开头',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (
    Array.from(customSubfolder).length > MAX_SUBFOLDER_NAME_CHARS ||
    SUBFOLDER_UTF8_ENCODER.encode(customSubfolder).length > MAX_SUBFOLDER_NAME_UTF8_BYTES
  ) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称过长（最多 120 个字符且 UTF-8 不超过 255 字节）',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  const dotIdx = customSubfolder.indexOf('.');
  const rawStem = dotIdx === -1 ? customSubfolder : customSubfolder.slice(0, dotIdx);
  if (WINDOWS_RESERVED_DEVICE_NAMES.has(rawStem.trimEnd().toUpperCase())) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能使用 Windows 系统保留设备名（如 CON、PRN、AUX、NUL、COM1–COM9、LPT1–LPT9）',
      isLiveError: dotIdx !== -1,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (/[\s.]$/.test(customSubfolder)) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能以空格或点号（.）结尾',
      isLiveError: false,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (
    existingSiblings &&
    existingSiblings.length > 0 &&
    !existingSiblings.includes(customSubfolder)
  ) {
    const lowered = customSubfolder.toLowerCase();
    const conflict = existingSiblings.find((sib) => sib.toLowerCase() === lowered);
    if (conflict !== undefined) {
      return {
        valid: false,
        nextPath: null,
        error: `当前目录下已存在仅大小写不同的同名子目录「${conflict}」，为兼容 Windows/SMB 已拒绝创建`,
        isLiveError: false,
        code: 'SUBFOLDER_CASE_CONFLICT',
      };
    }
  }
  const base = currentPath.replace(/\/+$/, '') || '';
  return {
    valid: true,
    nextPath: `${base}/${customSubfolder}`,
    error: null,
    isLiveError: false,
  };
}

export function mergeDirectoryOptions(
  existing: readonly string[],
  incoming: readonly string[],
  options?: { replace?: boolean; preservePaths?: readonly (string | undefined | null)[] },
): string[] {
  const cleanIncoming = incoming.filter(
    (item): item is string => typeof item === 'string' && item.trim().length > 0,
  );
  const cleanPreserved = (options?.preservePaths ?? []).filter(
    (item): item is string => typeof item === 'string' && item.trim().length > 0,
  );
  if (options?.replace) {
    return Array.from(new Set([...cleanIncoming, ...cleanPreserved]));
  }
  const cleanExisting = existing.filter(
    (item): item is string => typeof item === 'string' && item.trim().length > 0,
  );
  return Array.from(new Set([...cleanExisting, ...cleanIncoming, ...cleanPreserved]));
}
