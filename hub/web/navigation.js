(function (root) {
  function stripWinDrivePrefix(p) {
    return String(p || '').replace(/^\/[A-Za-z]:(?=\/|$)/, '');
  }
  function basePrefix(pathname, injectedPrefix) {
    const cleanInjected = stripWinDrivePrefix(String(injectedPrefix || '').trim());
    if (cleanInjected.startsWith('/plugin/')) return cleanInjected.replace(/\/+$/, '');
    const cleanPath = stripWinDrivePrefix(pathname);
    const match = cleanPath.match(/(\/plugin\/[^/]+\/pluginhub)(?:\/|$)/);
    return match ? match[1] : '';
  }
  function resourceUrl(prefix, path) {
    const cleanPrefix = stripWinDrivePrefix(prefix).replace(/\/+$/, '');
    return `${cleanPrefix}/${String(path || '').replace(/^\/+/, '')}`;
  }
  const api = { basePrefix, resourceUrl };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.HubNavigation = api;
})(globalThis);
