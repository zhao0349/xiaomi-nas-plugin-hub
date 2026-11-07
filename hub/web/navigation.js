(function (root) {
  function basePrefix(pathname, injectedPrefix) {
    if (injectedPrefix && injectedPrefix.startsWith('/plugin/')) return injectedPrefix.replace(/\/$/, '');
    const match = pathname.match(/(\/plugin\/[^/]+\/pluginhub)(?:\/|$)/);
    return match ? match[1] : '';
  }
  function resourceUrl(prefix, path) {
    return `${prefix}/${path.replace(/^\/+/, '')}`;
  }
  const api = { basePrefix, resourceUrl };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.HubNavigation = api;
})(globalThis);
