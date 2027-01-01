// SPDX-License-Identifier: GPL-3.0-only
// Serve from the packaged UI. Keep media requests on the host-provided origin.
(() => {
  const host = globalThis.__MICRO_APP_PUBLIC_PATH__ || window.__MICRO_APP_PUBLIC_PATH__;
  const base = typeof host === 'string' && /^https?:\/\//i.test(host) ? host : document.baseURI;
  const prefix = document.querySelector('meta[name="plugin-base-path"]')?.content;
  const active = new WeakMap();

  function endpoint(action) {
    if (!/^\/(?!\/)/.test(prefix || '')) throw Error('请从已安装的插件页面打开。');
    return new URL(prefix.replace(/\/$/, '') + '/_hub/media/' + action, base);
  }

  async function api(action, csrf, body, extraOptions) {
    const options = { credentials: 'include', cache: 'no-store', ...extraOptions };
    if (body) Object.assign(options, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
      body: JSON.stringify(body),
    });
    const res = await fetch(endpoint(action), options);
    if (!res.ok) {
      const err = Error('媒体请求失败（HTTP ' + res.status + '），请检查登录、目录授权和原片权限。');
      err.status = res.status;
      throw err;
    }
    return res.json();
  }

  // Prepare before the user's click. The same video element handles playback and seek.
  async function prepare(video, assetId, onError) {
    active.get(video)?.();
    let timer, play, csrf, csrfExpiresAt = 0, stopped = false, refreshing = false;
    function onVisibility() {
      if (!document.hidden) maybeRenew();
    }
    function onOnline() {
      maybeRenew();
    }
    function stop() {
      if (stopped) return;
      stopped = true;
      clearTimeout(timer);
      document.removeEventListener?.('visibilitychange', onVisibility);
      window.removeEventListener?.('online', onOnline);
      video.removeEventListener('error', failed);
      if (active.get(video) === stop) {
        active.delete(video);
        video.pause();
        video.removeAttribute('src');
        video.load();
      }
      if (play) close(play);
    }
    function close(item) {
      api('session', csrf, { playId: item.playId, close: true }, { keepalive: true }).catch(() => {});
    }
    function failed() {
      stop();
      onError?.(Error('当前设备无法播放原片，请检查媒体授权、网络和解码支持。'));
    }
    async function ensureContext() {
      const nowSec = Math.floor(Date.now() / 1000);
      if (csrf && (!csrfExpiresAt || nowSec < csrfExpiresAt - 90)) return;
      const ctx = await api('context');
      if (stopped) return;
      csrf = ctx.csrf;
      csrfExpiresAt = typeof ctx.csrfExpiresAt === 'number' ? ctx.csrfExpiresAt : nowSec + 3600;
    }
    function schedule(next) {
      clearTimeout(timer);
      const waitSec = next.ttlSec <= 30
        ? Math.max(1, Math.floor(next.ttlSec / 2))
        : Math.max(5, Math.min(next.ttlSec - 60, Math.floor(next.ttlSec * 0.75)));
      timer = setTimeout(() => runRefresh(0), waitSec * 1000);
    }
    async function refresh() {
      await ensureContext();
      if (stopped) return null;
      let next;
      try {
        next = await api('session', csrf, { assetId, playId: play?.playId });
      } catch (err) {
        if (err && err.status === 403 && play && !stopped && (!csrfExpiresAt || Date.now() / 1000 >= csrfExpiresAt - 120)) {
          csrf = null;
          csrfExpiresAt = 0;
          await ensureContext();
          if (stopped) return null;
          next = await api('session', csrf, { assetId, playId: play.playId });
        } else {
          throw err;
        }
      }
      if (stopped) { close(next); return null; }
      if (typeof next.ttlSec !== 'number' || next.ttlSec <= 5) {
        throw Error('播放授权即将到期，请重新打开原片。');
      }
      play = next;
      schedule(next);
      return next;
    }
    function runRefresh(attempt) {
      if (stopped || refreshing) return;
      refreshing = true;
      refresh().catch(error => {
        if (stopped) return;
        const nowSec = Date.now() / 1000;
        const hasTime = play && typeof play.expiresAt === 'number' && nowSec < play.expiresAt - 10;
        if (attempt < 2 && hasTime) {
          clearTimeout(timer);
          timer = setTimeout(() => runRefresh(attempt + 1), attempt === 0 ? 2000 : 5000);
          return;
        }
        stop();
        onError?.(error);
      }).finally(() => { refreshing = false; });
    }
    function maybeRenew() {
      if (stopped || refreshing || !play || typeof play.expiresAt !== 'number') return;
      if (Date.now() / 1000 >= play.expiresAt - 90) {
        clearTimeout(timer);
        runRefresh(0);
      }
    }
    active.set(video, stop);
    try {
      await refresh();
      if (stopped) return stop;
      const src = new URL(play.src, base);
      if (src.href !== endpoint(play.playId + '/file').href) throw Error('播放地址与当前入口不符。');
      video.playsInline = true;
      video.controls = true;
      video.addEventListener('error', failed);
      document.addEventListener?.('visibilitychange', onVisibility);
      window.addEventListener?.('online', onOnline);
      video.src = src.href;
      return stop;
    } catch (error) {
      stop();
      throw error;
    }
  }

  async function accessUrl() {
    const ctx = await api('context');
    return ctx.lan ? endpoint('access').href : null;
  }

  window.xmhubMedia = { prepare, accessUrl };
})();
