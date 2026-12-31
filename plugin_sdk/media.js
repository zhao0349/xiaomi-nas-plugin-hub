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

  async function api(action, csrf, body) {
    const options = { credentials: 'include', cache: 'no-store' };
    if (body) Object.assign(options, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
      body: JSON.stringify(body),
    });
    const res = await fetch(endpoint(action), options);
    if (!res.ok) throw Error('媒体请求失败（HTTP ' + res.status + '），请检查登录、目录授权和原片权限。');
    return res.json();
  }

  // Prepare before the user's click. The same video element handles playback and seek.
  async function prepare(video, assetId, onError) {
    active.get(video)?.();
    let timer, play, csrf, stopped = false;
    function stop() {
      if (stopped) return;
      stopped = true;
      clearTimeout(timer);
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
      api('session', csrf, { playId: item.playId, close: true }).catch(() => {});
    }
    function failed() {
      stop();
      onError?.(Error('当前设备无法播放原片，请检查媒体授权、网络和解码支持。'));
    }
    async function refresh() {
      const next = await api('session', csrf, { assetId, playId: play?.playId });
      if (stopped) { close(next); return; }
      play = next;
      if (next.ttlSec <= 30) throw Error('播放授权即将到期，请重新打开原片。');
      timer = setTimeout(() => refresh().catch(error => {
        if (!stopped) { stop(); onError?.(error); }
      }), (next.ttlSec - 30) * 1000);
    }
    active.set(video, stop);
    try {
      ({ csrf } = await api('context'));
      if (stopped) return stop;
      await refresh();
      if (stopped) return stop;
      const src = new URL(play.src, base);
      if (src.href !== endpoint(play.playId + '/file').href) throw Error('播放地址与当前入口不符。');
      video.playsInline = true;
      video.controls = true;
      video.addEventListener('error', failed);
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
