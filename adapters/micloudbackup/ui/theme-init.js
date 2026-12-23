(function () {
  var STORAGE_KEY = 'xiaomi_nas_ui_theme';
  var mode = 'auto';
  try {
    var saved = window.localStorage.getItem(STORAGE_KEY);
    if (saved === 'light' || saved === 'dark' || saved === 'auto') {
      mode = saved;
    }
  } catch (_e) {
    mode = 'auto';
  }

  var prefersDark = false;
  try {
    prefersDark = Boolean(
      window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches
    );
  } catch (_e) {
    prefersDark = false;
  }

  var resolved = mode === 'auto' ? (prefersDark ? 'dark' : 'light') : mode;
  var root = document.documentElement;
  root.setAttribute('data-theme', resolved);
  root.setAttribute('data-theme-mode', mode);

  var supportsBlur = false;
  try {
    supportsBlur = Boolean(
      window.CSS &&
        typeof window.CSS.supports === 'function' &&
        (window.CSS.supports('backdrop-filter', 'blur(16px)') ||
          window.CSS.supports('-webkit-backdrop-filter', 'blur(16px)'))
    );
  } catch (_e) {
    supportsBlur = false;
  }
  root.setAttribute('data-glass-capability', supportsBlur ? 'full' : 'fallback');

  var themeColor = resolved === 'dark' ? '#0B0F17' : '#F2F5F9';
  var meta = document.querySelector('meta[name="theme-color"]');
  if (!meta && document.head) {
    meta = document.createElement('meta');
    meta.setAttribute('name', 'theme-color');
    document.head.appendChild(meta);
  }
  if (meta) {
    meta.setAttribute('content', themeColor);
  }
})();
