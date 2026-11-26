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
