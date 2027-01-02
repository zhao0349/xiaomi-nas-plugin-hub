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
