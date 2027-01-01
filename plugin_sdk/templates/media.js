// SPDX-License-Identifier: GPL-3.0-only
(() => {
  const video = document.querySelector('video');
  const sample = document.querySelector('#sample');
  const output = document.querySelector('output');
  const open = document.querySelector('#open');
  const close = document.querySelector('#close');
  const access = document.querySelector('a');
  let selection = 0;
  function stop(message) {
    selection++;
    window.xmhubMedia.stop(video);
    sample.disabled = false;
    open.disabled = false;
    close.disabled = true;
    output.textContent = message;
  }
  if (!window.xmhubMedia || !document.querySelector('meta[name="plugin-base-path"]').content.startsWith('/')) {
    open.disabled = true;
    output.textContent = '本地预览仅展示界面。请安装签名包后测试原片。';
    return;
  }
  window.xmhubMedia.accessUrl().then(url => {
    if (url) {
      access.href = url;
      access.hidden = false;
    }
  }).catch(() => {
    if (!selection) output.textContent = '获取播放环境失败，请重新打开插件。';
  });
  open.onclick = async () => {
    const current = ++selection;
    sample.disabled = true;
    open.disabled = true;
    close.disabled = false;
    output.textContent = '正在检查原片权限…';
    try {
      await window.xmhubMedia.prepare(video, sample.value, err => stop(err.message));
      if (current === selection) output.textContent = '请使用播放器的播放按钮开始。';
    } catch (err) {
      if (current === selection) stop(err.message);
    }
  };
  close.onclick = () => stop('已关闭原片。');
  window.addEventListener('pagehide', () => stop('请重新准备原片。'));
})();
