(function () {
  function stripWinDrivePrefix(p) {
    return String(p || '').replace(/^\/[A-Za-z]:(?=\/|$)/, '');
  }

  function clearElement(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function detectChannel() {
    var win = window;
    var loc = win.location || {};
    var pathname = String(loc.pathname || '');
    var protocol = String(loc.protocol || '').toLowerCase();
    var metaPrefix = document.querySelector('meta[name="plugin-base-path"]')?.getAttribute('content') || '';
    if (
      Boolean(win.__MICRO_APP_ENVIRONMENT__) ||
      Boolean(win.__MICRO_APP_PUBLIC_PATH__) ||
      Boolean(globalThis.__MICRO_APP_ENVIRONMENT__) ||
      Boolean(globalThis.__MICRO_APP_PUBLIC_PATH__) ||
      protocol === 'file:' ||
      /^\/[A-Za-z]:\/plugin\//.test(pathname) ||
      /^\/[A-Za-z]:\/plugin\//.test(metaPrefix)
    ) {
      return 'desktop_micro_app';
    }
    if (
      /^\/plugin\/u?\d+\/xmhubweb\d+(?:\/|$)/.test(stripWinDrivePrefix(pathname)) ||
      stripWinDrivePrefix(metaPrefix).indexOf('/plugin/') === 0
    ) {
      return 'mobile_app_webview';
    }
    return 'lan_browser';
  }

  function resolveOriginAndPrefix() {
    var microBase =
      (typeof globalThis !== 'undefined' && globalThis.__MICRO_APP_PUBLIC_PATH__) ||
      (typeof window !== 'undefined' && window.__MICRO_APP_PUBLIC_PATH__) ||
      '';
    var metaPrefix = stripWinDrivePrefix(
      document.querySelector('meta[name="plugin-base-path"]')?.getAttribute('content') || ''
    ).replace(/\/+$/, '');
    var cleanPath = stripWinDrivePrefix(window.location.pathname || '');
    var pathMatch = cleanPath.match(/^(\/plugin\/u?\d+\/xmhubweb\d+)(?:\/|$)/);
    var rawPrefix = metaPrefix && metaPrefix.indexOf('__') !== 0 ? metaPrefix : (pathMatch ? pathMatch[1] : '');
    var prefixMatch = rawPrefix.match(/^(\/plugin\/u?\d+\/xmhubweb\d+)$/);
    var prefix = prefixMatch ? prefixMatch[1] : '';

    var origin = '';
    var candidate = String(microBase || window.location.href || '').trim();
    if (candidate) {
      try {
        var parsed = new URL(candidate);
        if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
          origin = parsed.origin;
        }
      } catch (_e) {
        origin = '';
      }
    }
    return { origin: origin, prefix: prefix };
  }

  function formatModeBadge(mode) {
    if (mode === 'proxy_rewrite_base') return '子路径反代（重写 base）';
    if (mode === 'redirect') return '局域网直连引导';
    return '标准子路径反代';
  }

  function buildLanUrlInfo(app, origin) {
    var target = (app && app.target) || {};
    var scheme = target.scheme === 'https' ? 'https' : 'http';
    var portNum = Number(target.port);
    var port = Number.isInteger(portNum) && portNum >= 1024 && portNum <= 65535 ? portNum : 80;
    var rawEntryPath = String(target.entryPath || '/');
    var entryPath = rawEntryPath.charAt(0) === '/' && rawEntryPath.indexOf('//') !== 0 ? rawEntryPath : '/';
    var host = '';
    var isRelay = false;
    var sourceUrl = origin || window.location.href;
    try {
      var parsed = new URL(sourceUrl);
      if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
        host = parsed.hostname || '';
      }
    } catch (_e) {
      host = '';
    }
    if (!host || host === '127.0.0.1' || host === 'localhost' || host === '::1') {
      isRelay = true;
      host = '<NAS-局域网IP>';
    }
    var formattedHost = host.indexOf(':') >= 0 && host.indexOf('[') !== 0 ? '[' + host + ']' : host;
    return {
      url: scheme + '://' + formattedHost + ':' + String(port) + entryPath,
      isRelay: isRelay,
    };
  }

  function makeButton(label, cls, onClick) {
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'hg-btn ' + cls;
    btn.textContent = label;
    btn.addEventListener('click', onClick);
    return btn;
  }

  function setLiveFeedback(feedbackNode, message) {
    if (!feedbackNode) return;
    if (feedbackNode.textContent === message) {
      feedbackNode.textContent = '';
      if (typeof window.requestAnimationFrame === 'function') {
        window.requestAnimationFrame(function () {
          feedbackNode.textContent = message;
        });
      } else {
        window.setTimeout(function () {
          feedbackNode.textContent = message;
        }, 16);
      }
      return;
    }
    feedbackNode.textContent = message;
  }

  async function copyText(text, feedbackNode, manualInput) {
    try {
      await navigator.clipboard.writeText(text);
      if (manualInput) manualInput.hidden = true;
      setLiveFeedback(feedbackNode, '已复制到剪贴板');
    } catch (_err) {
      if (!manualInput) {
        setLiveFeedback(feedbackNode, '未能自动复制，请手动选中上方地址复制');
        return;
      }
      manualInput.hidden = false;
      manualInput.focus();
      manualInput.select();
      setLiveFeedback(feedbackNode, '未能自动复制，请手动复制已选中的地址');
    }
  }

  function renderGuidanceCard(opts) {
    var root = document.getElementById('webappShellRoot');
    var titleEl = document.getElementById('waShellTitle');
    var subEl = document.getElementById('waShellSubtitle');
    var bodyEl = document.getElementById('waShellBody');
    var actionsEl = document.getElementById('waShellActions');
    var iconEl = document.getElementById('waShellIcon');
    if (!root || !titleEl || !subEl || !bodyEl || !actionsEl) return;

    root.className = 'wa-shell';
    if (iconEl && opts.iconUrl) iconEl.src = opts.iconUrl;
    titleEl.textContent = opts.title || '自定义 Web 应用';
    subEl.textContent = opts.subtitle || '';
    clearElement(bodyEl);
    clearElement(actionsEl);

    if (opts.message) {
      var p = document.createElement('p');
      p.textContent = opts.message;
      bodyEl.appendChild(p);
    }

    var feedback = document.createElement('p');
    feedback.className = 'wa-copy-feedback';
    feedback.setAttribute('role', 'status');
    feedback.setAttribute('aria-live', 'polite');
    feedback.setAttribute('aria-atomic', 'true');

    if (opts.lanUrl) {
      var urlBox = document.createElement('pre');
      urlBox.className = 'wa-url-box';
      urlBox.textContent = opts.lanUrl;
      bodyEl.appendChild(urlBox);
      bodyEl.appendChild(feedback);

      if (opts.allowDirectOpen && !opts.isRelay && opts.channel !== 'desktop_micro_app') {
        actionsEl.appendChild(
          makeButton('在局域网中打开', 'hg-btn-primary', function () {
            window.open(opts.lanUrl, '_blank', 'noopener,noreferrer');
          })
        );
      }
      actionsEl.appendChild(
        makeButton('复制局域网地址', opts.allowDirectOpen && !opts.isRelay && opts.channel !== 'desktop_micro_app' ? 'hg-btn-glass' : 'hg-btn-primary', function () {
          copyText(opts.lanUrl, feedback);
        })
      );
    }

    if (typeof opts.onRetry === 'function') {
      actionsEl.appendChild(makeButton('重试连接', 'hg-btn-glass', opts.onRetry));
    }
  }

  function renderDesktopIframe(app, appEntryUrl, iconUrl, lanInfo, onReload) {
    var root = document.getElementById('webappShellRoot');
    if (!root) return;
    clearElement(root);
    root.className = 'wa-shell is-iframe-mode';

    var bar = document.createElement('header');
    bar.className = 'wa-topbar';

    var left = document.createElement('div');
    left.className = 'wa-topbar-left';

    var img = document.createElement('img');
    img.className = 'wa-topbar-icon';
    img.src = iconUrl;
    img.alt = '';
    left.appendChild(img);

    var title = document.createElement('h1');
    title.className = 'wa-topbar-title';
    title.textContent = app.name;
    left.appendChild(title);

    var chip = document.createElement('span');
    chip.className = 'wa-mode-chip';
    chip.textContent = formatModeBadge(app.openMode);
    left.appendChild(chip);

    var right = document.createElement('div');
    right.className = 'wa-topbar-actions';

    var feedback = document.createElement('span');
    feedback.className = 'wa-copy-feedback';
    feedback.setAttribute('role', 'status');
    feedback.setAttribute('aria-live', 'polite');
    feedback.setAttribute('aria-atomic', 'true');
    right.appendChild(feedback);

    var manualInput = document.createElement('input');
    manualInput.className = 'wa-url-box';
    manualInput.setAttribute('aria-label', '局域网地址');
    manualInput.readOnly = true;
    manualInput.hidden = true;
    manualInput.value = lanInfo.url;

    right.appendChild(makeButton('刷新', 'hg-btn-glass', onReload));
    right.appendChild(
      makeButton('复制局域网地址', 'hg-btn-glass', function () {
        copyText(lanInfo.url, feedback, manualInput);
      })
    );

    bar.appendChild(left);
    bar.appendChild(right);
    root.appendChild(bar);
    root.appendChild(manualInput);

    var frameWrap = document.createElement('div');
    frameWrap.className = 'wa-frame-wrap';
    var frame = document.createElement('iframe');
    frame.className = 'wa-frame';
    frame.title = app.name;
    frame.src = appEntryUrl;
    frameWrap.appendChild(frame);
    root.appendChild(frameWrap);
  }

  function boot() {
    var channel = detectChannel();
    var info = resolveOriginAndPrefix();
    var baseUrl = (info.origin ? info.origin : '') + info.prefix;
    var statusUrl = (baseUrl ? baseUrl + '/shell-status' : './shell-status');
    var iconUrl = (baseUrl ? baseUrl + '/icon.png' : './icon.png');

    fetch(statusUrl, { credentials: 'same-origin', cache: 'no-store' })
      .then(function (resp) {
        if (!resp.ok) {
          throw new Error('HTTP ' + resp.status);
        }
        return resp.json();
      })
      .then(function (data) {
        if (!data || !data.ok || !data.app) {
          throw new Error('应用状态无效');
        }
        var app = data.app;
        var lanInfo = buildLanUrlInfo(app, info.origin);
        var rawEntry = String((app.target && app.target.entryPath) || '/');
        var entryPath = rawEntry.charAt(0) === '/' && rawEntry.indexOf('//') !== 0 ? rawEntry : '/';
        var appEntryUrl = info.prefix
          ? (info.origin ? info.origin : '') + info.prefix + '/app' + entryPath
          : './app' + entryPath;

        if (app.openMode === 'redirect') {
          var sub = lanInfo.isRelay
            ? '当前处于远程中继通道，该应用仅支持局域网直连访问。'
            : '该应用配置为局域网直连引导模式（不经小米反代通道）。';
          var msg = lanInfo.isRelay
            ? '请在连接到家庭局域网后，使用以下地址在浏览器中打开（请将 <NAS-局域网IP> 替换为实际 NAS 地址）：'
            : (channel === 'desktop_micro_app'
              ? '为避免替换桌面客户端主窗口，请复制以下局域网地址并在系统浏览器中打开：'
              : '请使用以下局域网地址在浏览器中打开该应用：');
          renderGuidanceCard({
            title: app.name,
            subtitle: sub,
            message: msg,
            lanUrl: lanInfo.url,
            isRelay: lanInfo.isRelay,
            allowDirectOpen: !lanInfo.isRelay,
            channel: channel,
            iconUrl: iconUrl,
          });
          return;
        }

        if (!data.reachable) {
          renderGuidanceCard({
            title: app.name,
            subtitle: '目标回环服务当前不可达（127.0.0.1:' + String(app.target && app.target.port) + '）',
            message: data.probeError || '请确认对应容器或本地服务已启动并监听端口。',
            lanUrl: lanInfo.url,
            isRelay: lanInfo.isRelay,
            allowDirectOpen: false,
            channel: channel,
            iconUrl: iconUrl,
            onRetry: boot,
          });
          return;
        }

        if (channel === 'mobile_app_webview') {
          window.location.replace(appEntryUrl);
          return;
        }

        renderDesktopIframe(app, appEntryUrl, iconUrl, lanInfo, function () {
          var existing = document.querySelector('.wa-frame');
          if (existing) {
            existing.src = appEntryUrl;
          }
        });
      })
      .catch(function (err) {
        renderGuidanceCard({
          title: document.getElementById('waShellTitle')?.textContent || '自定义 Web 应用',
          subtitle: '无法加载应用入口状态',
          message: err && err.message ? err.message : '网络请求失败，请检查 NAS 服务状态后重试。',
          iconUrl: iconUrl,
          onRetry: boot,
        });
      });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
