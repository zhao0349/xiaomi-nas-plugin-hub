export type ValidationResult =
  | { valid: true }
  | { valid: false; message: string };

const DOCKER_REGISTRY_RE =
  /^([a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*)(?::([0-9]{1,5}))?$/;
const DOCKER_PATH_SEGMENT_RE = /^[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*$/;
const DOCKER_TAG_RE = /^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$/;
const DOCKER_SHA256_DIGEST_RE = /^sha256:[0-9a-f]{64}$/;
const COMPOSE_STACK_NAME_RE = /^[a-z0-9][a-z0-9_-]{1,63}$/;
const COMPOSE_TOP_LEVEL_SERVICES_LINE_RE =
  /^(?:services|"services"|'services')[ \t]*:(?:[ \t]*(?:#.*)?|[ \t]*\{.*\}[ \t]*(?:#.*)?)$/;
const COMPOSE_TOP_LEVEL_NAME_LINE_RE =
  /^(?:name|"name"|'name')[ \t]*:[ \t]*['"]?([A-Za-z0-9][A-Za-z0-9_-]{1,63})['"]?[ \t]*(?:#.*)?$/;

function getComposeYamlTopLevelLines(normalizedContent: string): string[] {
  const contentLines: Array<{ indent: number; trimmedLeft: string }> = [];
  for (const rawLine of normalizedContent.split(/\r?\n/)) {
    const trimmedLeft = rawLine.replace(/^[ \t]+/, '');
    if (!trimmedLeft || trimmedLeft.startsWith('#')) {
      continue;
    }
    contentLines.push({
      indent: rawLine.length - trimmedLeft.length,
      trimmedLeft,
    });
  }
  if (contentLines.length === 0) {
    return [];
  }
  let minIndent = contentLines[0].indent;
  for (let i = 1; i < contentLines.length; i += 1) {
    if (contentLines[i].indent < minIndent) {
      minIndent = contentLines[i].indent;
    }
  }
  return contentLines
    .filter((line) => line.indent === minIndent)
    .map((line) => line.trimmedLeft);
}

function isValidDockerRegistry(segment: string): boolean {
  const match = DOCKER_REGISTRY_RE.exec(segment);
  if (!match) {
    return false;
  }
  const portRaw = match[2];
  if (portRaw !== undefined) {
    const port = Number(portRaw);
    if (!Number.isInteger(port) || port < 1 || port > 65535) {
      return false;
    }
  }
  return true;
}

export function validateDockerImageRef(value: string): ValidationResult {
  const trimmed = value.trim();
  if (!trimmed) {
    return {
      valid: false,
      message: '请输入镜像名称与标签（例如 nginx:latest 或 lscr.io/linuxserver/transmission:latest）。',
    };
  }
  if (/\s/.test(trimmed)) {
    return { valid: false, message: '镜像名称不能包含空格或换行符。' };
  }

  let beforeDigest = trimmed;
  const atIndex = trimmed.indexOf('@');
  if (atIndex !== -1) {
    if (trimmed.indexOf('@', atIndex + 1) !== -1) {
      return { valid: false, message: '镜像摘要格式无效，仅允许单个 @sha256: 摘要。' };
    }
    const digest = trimmed.slice(atIndex + 1);
    if (!DOCKER_SHA256_DIGEST_RE.test(digest)) {
      return { valid: false, message: '镜像摘要须为 @sha256: 后接 64 位小写十六进制字符。' };
    }
    beforeDigest = trimmed.slice(0, atIndex);
  }

  let namePart = beforeDigest;
  const lastSlash = beforeDigest.lastIndexOf('/');
  const lastColon = beforeDigest.lastIndexOf(':');
  if (lastColon > lastSlash) {
    const tag = beforeDigest.slice(lastColon + 1);
    namePart = beforeDigest.slice(0, lastColon);
    if (!DOCKER_TAG_RE.test(tag)) {
      return {
        valid: false,
        message: '镜像标签格式无效，仅允许字母、数字、点、下划线和连字符，且不能以点或连字符开头。',
      };
    }
  }

  if (!namePart || namePart.length > 255 || namePart.startsWith('/') || namePart.endsWith('/')) {
    return { valid: false, message: '镜像仓库名称格式无效，请检查路径语法。' };
  }

  if (/[A-Z]/.test(namePart)) {
    return { valid: false, message: '镜像仓库名称须使用小写字母，不能包含大写字母。' };
  }

  const segments = namePart.split('/');
  if (segments.some((seg) => !seg)) {
    return { valid: false, message: '镜像仓库名称不能包含连续斜杠或空路径段。' };
  }

  let repoSegments = segments;
  if (
    segments.length > 1 &&
    (segments[0].includes('.') || segments[0].includes(':') || segments[0] === 'localhost')
  ) {
    if (!isValidDockerRegistry(segments[0])) {
      return { valid: false, message: '镜像仓库地址或端口格式无效。' };
    }
    repoSegments = segments.slice(1);
  }

  if (repoSegments.length === 0 || repoSegments.some((seg) => !DOCKER_PATH_SEGMENT_RE.test(seg))) {
    return {
      valid: false,
      message: '镜像名称格式无效，仅支持小写 Docker 仓库语法（如 nginx:latest 或 ghcr.io/org/app:v1）。',
    };
  }

  return { valid: true };
}

export function normalizeComposeStackName(value: string): string {
  return value.trim().toLowerCase();
}

export function resolveComposeStackName(manualInput: string, composeContent: string): string {
  const manual = normalizeComposeStackName(manualInput);
  if (manual) {
    return manual;
  }
  const normalizedContent = composeContent.replace(/^\uFEFF/, '');
  const trimmed = normalizedContent.trim();
  if (trimmed.startsWith('{')) {
    try {
      const parsed: unknown = JSON.parse(trimmed);
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        const rawName = (parsed as Record<string, unknown>).name;
        if (typeof rawName === 'string') {
          return normalizeComposeStackName(rawName);
        }
      }
    } catch {
      return '';
    }
    return '';
  }
  for (const line of getComposeYamlTopLevelLines(normalizedContent)) {
    const nameMatch = COMPOSE_TOP_LEVEL_NAME_LINE_RE.exec(line);
    if (nameMatch) {
      return nameMatch[1].toLowerCase();
    }
  }
  return '';
}

export function validateComposeStackName(value: string): ValidationResult {
  const trimmed = value.trim();
  if (!trimmed) {
    return { valid: false, message: '请填写 Compose 编排栈名称（或在 YAML 顶层声明 name 字段）。' };
  }
  if (!COMPOSE_STACK_NAME_RE.test(trimmed)) {
    return {
      valid: false,
      message: '编排栈名称须以小写字母或数字开头，长度 2–64 个字符，仅允许小写字母、数字、连字符和下划线。',
    };
  }
  return { valid: true };
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function validateComposeYaml(value: string): ValidationResult {
  const normalized = value.replace(/^\uFEFF/, '');
  const trimmed = normalized.trim();
  if (!trimmed) {
    return { valid: false, message: '请填写 Docker Compose 配置内容（支持 YAML 或 JSON）。' };
  }
  if (normalized.includes('\0')) {
    return { valid: false, message: 'Compose 内容不能包含非法空字节。' };
  }
  if (trimmed.startsWith('{')) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(trimmed);
    } catch {
      return { valid: false, message: 'JSON 格式的 Compose 内容解析失败，请检查语法。' };
    }
    if (!isPlainRecord(parsed)) {
      return { valid: false, message: 'Compose 顶层结构必须为映射对象。' };
    }
    if (!isPlainRecord(parsed.services) || Object.keys(parsed.services).length === 0) {
      return { valid: false, message: 'Compose 必须包含非空的顶层 services 对象。' };
    }
    return { valid: true };
  }
  const topLevelLines = getComposeYamlTopLevelLines(normalized);
  if (!topLevelLines.some((line) => COMPOSE_TOP_LEVEL_SERVICES_LINE_RE.test(line))) {
    return { valid: false, message: 'Compose YAML 必须包含顶层 services: 服务映射。' };
  }
  return { valid: true };
}

function parseUrlWithProtocols(
  value: string,
  allowedProtocols: readonly string[],
  messages: { empty: string; whitespace: string; protocol: string; invalid: string },
): ValidationResult {
  const trimmed = value.trim();
  if (!trimmed) {
    return { valid: false, message: messages.empty };
  }
  if (/\s/.test(trimmed)) {
    return { valid: false, message: messages.whitespace };
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return { valid: false, message: messages.invalid };
  }
  if (!allowedProtocols.includes(parsed.protocol)) {
    return { valid: false, message: messages.protocol };
  }
  if (!/^[a-z][a-z0-9+.-]*:\/\/[^/\s]/i.test(trimmed) || !parsed.hostname) {
    return { valid: false, message: messages.invalid };
  }
  return { valid: true };
}

export function validateRtspUrl(value: string): ValidationResult {
  return parseUrlWithProtocols(value, ['rtsp:', 'rtsps:'], {
    empty: '请输入 RTSP 码流地址（须以 rtsp:// 或 rtsps:// 开头）。',
    whitespace: 'RTSP 地址不能包含空格或换行符。',
    protocol: '仅支持 rtsp:// 或 rtsps:// 协议的摄像机码流地址。',
    invalid: '请输入有效的 RTSP 地址（例如 rtsp://192.168.31.120:554/Streaming/Channels/101）。',
  });
}

export function validateHttpUrl(value: string): ValidationResult {
  return parseUrlWithProtocols(value, ['http:', 'https:'], {
    empty: '请输入 WebDAV 服务地址（须以 http:// 或 https:// 开头）。',
    whitespace: '服务地址不能包含空格或换行符。',
    protocol: '仅支持 http:// 或 https:// 协议的服务地址。',
    invalid: '请输入有效的 HTTP / HTTPS 地址（例如 https://dav.example.com/webdav）。',
  });
}

export function validateHttpsUrl(value: string): ValidationResult {
  return parseUrlWithProtocols(value, ['https:'], {
    empty: '请输入 NAS 局域网 HTTPS 地址（仅允许 https://）。',
    whitespace: 'HTTPS 地址不能包含空格或换行符。',
    protocol: '仅允许 https:// 协议的局域网地址，不支持 http:// 或其他协议。',
    invalid: '请输入有效的 HTTPS 地址（例如 https://192.168.31.10:9303）。',
  });
}

export function validateDownloadUri(value: string): ValidationResult {
  const trimmed = value.trim();
  if (!trimmed) {
    return { valid: false, message: '请先输入下载链接（magnet:? 磁力链接或 http:// / https:// 地址）。' };
  }
  if (/\s/.test(trimmed)) {
    return { valid: false, message: '下载链接不能包含空格或换行符。' };
  }
  if (/^magnet:\?/i.test(trimmed)) {
    const params = new URLSearchParams(trimmed.slice('magnet:?'.length));
    const xt = params.get('xt')?.trim() ?? '';
    if (!xt) {
      return { valid: false, message: '磁力链接缺少有效的 xt= 资源标识参数。' };
    }
    return { valid: true };
  }
  return parseUrlWithProtocols(trimmed, ['http:', 'https:'], {
    empty: '请先输入下载链接（magnet:? 磁力链接或 http:// / https:// 地址）。',
    whitespace: '下载链接不能包含空格或换行符。',
    protocol: '仅支持 magnet:? 磁力链接或 http:// / https:// 下载地址。',
    invalid: '请输入有效的 magnet:? 磁力链接或 http:// / https:// 下载地址。',
  });
}
