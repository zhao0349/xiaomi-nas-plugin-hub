export type ValidationResult =
  | { valid: true }
  | { valid: false; message: string };

const DOCKER_REGISTRY_RE =
  /^([a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*)(?::([0-9]{1,5}))?$/;
const DOCKER_PATH_SEGMENT_RE = /^[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*$/;
const DOCKER_TAG_RE = /^[a-z0-9_][a-z0-9._-]{0,127}$/;
const DOCKER_SHA256_DIGEST_RE = /^sha256:[0-9a-f]{64}$/;
const COMPOSE_STACK_NAME_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const COMPOSE_TOP_LEVEL_SERVICES_RE =
  /^services[ \t]*:(?:[ \t]*(?:#.*)?|[ \t]*\{.*\}[ \t]*(?:#.*)?)\r?$/m;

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
  if (/[A-Z]/.test(trimmed)) {
    return { valid: false, message: '镜像名称须使用小写字母，不能包含大写字母。' };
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
      return { valid: false, message: '镜像标签格式无效，仅允许小写字母、数字、点、下划线和连字符。' };
    }
  }

  if (!namePart || namePart.length > 255 || namePart.startsWith('/') || namePart.endsWith('/')) {
    return { valid: false, message: '镜像仓库名称格式无效，请检查路径语法。' };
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

export function validateComposeStackName(value: string): ValidationResult {
  const trimmed = value.trim();
  if (!trimmed) {
    return { valid: false, message: '请填写 Compose 编排栈名称（或在 YAML 顶层声明 name 字段）。' };
  }
  if (!COMPOSE_STACK_NAME_RE.test(trimmed)) {
    return {
      valid: false,
      message: '编排栈名称须以小写字母或数字开头，仅允许小写字母、数字、连字符和下划线，且不超过 64 个字符。',
    };
  }
  return { valid: true };
}

function hasBalancedYamlDelimiters(text: string): boolean {
  const stack: string[] = [];
  let inSingleQuote = false;
  let inDoubleQuote = false;

  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    const prev = i > 0 ? text[i - 1] : '\n';

    if (inSingleQuote) {
      if (ch === "'") {
        if (text[i + 1] === "'") {
          i += 1;
        } else {
          inSingleQuote = false;
        }
      }
      continue;
    }

    if (inDoubleQuote) {
      if (ch === '\\') {
        i += 1;
      } else if (ch === '"') {
        inDoubleQuote = false;
      }
      continue;
    }

    if (ch === '#' && (prev === '\n' || prev === '\r' || prev === ' ' || prev === '\t')) {
      while (i < text.length && text[i] !== '\n') {
        i += 1;
      }
      continue;
    }

    if (ch === "'" && /[\s:,[\]{}-]/.test(prev)) {
      inSingleQuote = true;
      continue;
    }
    if (ch === '"' && /[\s:,[\]{}-]/.test(prev)) {
      inDoubleQuote = true;
      continue;
    }

    if (ch === '[' || ch === '{') {
      stack.push(ch);
    } else if (ch === ']' || ch === '}') {
      const expected = ch === ']' ? '[' : '{';
      if (stack.length === 0 || stack[stack.length - 1] !== expected) {
        return false;
      }
      stack.pop();
    }
  }

  return !inSingleQuote && !inDoubleQuote && stack.length === 0;
}

export function validateComposeYaml(value: string): ValidationResult {
  const trimmed = value.trim();
  if (!trimmed) {
    return { valid: false, message: '请填写 Docker Compose YAML 配置内容。' };
  }
  if (!hasBalancedYamlDelimiters(value)) {
    return { valid: false, message: 'Compose YAML 存在未闭合的引号或括号，请检查语法。' };
  }
  if (!COMPOSE_TOP_LEVEL_SERVICES_RE.test(value)) {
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
