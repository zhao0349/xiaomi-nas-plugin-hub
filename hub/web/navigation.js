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
  const HUB_PATH_REGEX = /(\/plugin\/[^/]+\/pluginhub)(?:\/|$)/;

  function hostChannel(win, injectedBasePath) {
    const target = win || (typeof window !== 'undefined' ? window : null);
    const trimmedInjected = String(injectedBasePath || '').trim();
    if (!target) {
      if (/^\/[A-Za-z]:\/plugin\//.test(trimmedInjected)) return 'desktop_micro_app';
      if (HUB_PATH_REGEX.test(trimmedInjected) || trimmedInjected.startsWith('/plugin/')) {
        return 'mobile_app_webview';
      }
      return 'lan_browser';
    }
    const loc = target.location || {};
    const pathname = String(loc.pathname || '');
    const protocol = String(loc.protocol || '').toLowerCase();
    if (
      Boolean(target.__MICRO_APP_ENVIRONMENT__) ||
      Boolean(target.__MICRO_APP_PUBLIC_PATH__) ||
      Boolean(globalThis.__MICRO_APP_ENVIRONMENT__) ||
      Boolean(globalThis.__MICRO_APP_PUBLIC_PATH__) ||
      protocol === 'file:' ||
      /^\/[A-Za-z]:\/plugin\//.test(pathname) ||
      /^\/[A-Za-z]:\/plugin\//.test(trimmedInjected)
    ) {
      return 'desktop_micro_app';
    }
    if (
      HUB_PATH_REGEX.test(pathname) ||
      HUB_PATH_REGEX.test(trimmedInjected) ||
      trimmedInjected.startsWith('/plugin/')
    ) {
      return 'mobile_app_webview';
    }
    return 'lan_browser';
  }

  const api = { basePrefix, resourceUrl, hostChannel };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.HubNavigation = api;
})(globalThis);
