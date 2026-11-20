(function (root) {
  function stripWinDrivePrefix(p) {
    return String(p || '').replace(/^\/[A-Za-z]:(?=\/|$)/, '');
  }
  function assertSafePathSegment(p) {
    const raw = String(p || '').trim();
    if (!raw) return '';
    if (
      /^\/\//.test(raw) ||
      /^\/?[A-Za-z]:(?:[\\/]|$)/.test(raw) ||
      /^[A-Za-z][A-Za-z0-9+.-]*:/.test(raw) ||
      raw.includes('\\')
    ) {
      throw new Error('Invalid Hub resource path');
    }
    const pathOnly = raw.split(/[?#]/)[0];
    let decodedPath = pathOnly;
    try {
      decodedPath = decodeURIComponent(pathOnly);
    } catch {
      throw new Error('Invalid Hub resource path');
    }
    if (decodedPath.includes('\\') || /(?:^|\/)\.\.(?:\/|$)/.test(pathOnly) || /(?:^|\/)\.\.(?:\/|$)/.test(decodedPath)) {
      throw new Error('Invalid Hub resource path');
    }
    return raw;
  }
  function basePrefix(pathname, injectedPrefix) {
    const cleanInjected = stripWinDrivePrefix(String(injectedPrefix || '').trim());
    if (cleanInjected.startsWith('/plugin/')) return cleanInjected.replace(/\/+$/, '');
    const cleanPath = stripWinDrivePrefix(pathname);
    const match = cleanPath.match(/(\/plugin\/[^/]+\/pluginhub)(?:\/|$)/);
    return match ? match[1] : '';
  }
  function resourceUrl(prefix, path) {
    const cleanPrefix = stripWinDrivePrefix(String(prefix || '').trim()).replace(/\/+$/, '');
    if (
      cleanPrefix &&
      (cleanPrefix.includes('\\') ||
        /^\/\//.test(cleanPrefix) ||
        /^[A-Za-z][A-Za-z0-9+.-]*:/.test(cleanPrefix) ||
        /(?:^|\/)\.\.(?:\/|$)/.test(cleanPrefix))
    ) {
      throw new Error('Invalid Hub base prefix');
    }
    const safeRel = assertSafePathSegment(path).replace(/^\/+/, '');
    if (!cleanPrefix) {
      return safeRel ? `./${safeRel}` : './';
    }
    return `${cleanPrefix}/${safeRel}`;
  }
  const api = { basePrefix, resourceUrl };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.HubNavigation = api;
})(globalThis);
