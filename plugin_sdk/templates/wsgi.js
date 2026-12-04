// SPDX-License-Identifier: GPL-3.0-only
(() => {
  const form = document.querySelector('form');
  const keyword = form.elements.keyword;
  const results = document.querySelector('#results');
  const submit = form.querySelector('button');

  function endpoint(term) {
    const publicPath = globalThis.__MICRO_APP_PUBLIC_PATH__ || window.__MICRO_APP_PUBLIC_PATH__;
    const base = typeof publicPath === 'string' && /^https?:\/\//i.test(publicPath)
      ? publicPath : document.baseURI;
    const prefix = document.querySelector('meta[name="plugin-base-path"]').content;
    const path = /^\/(?!\/)/.test(prefix) ? prefix.replace(/\/$/, '') + '/api/extensions' : './api/extensions';
    const url = new URL(path, base);
    url.searchParams.set('keyword', term);
    return url.href;
  }

  async function search() {
    submit.disabled = true;
    results.textContent = '正在查询…';
    try {
      const response = await fetch(endpoint(keyword.value), { credentials: 'include', cache: 'no-store' });
      if (!response.ok) throw new Error('查询失败（HTTP ' + response.status + '）');
      const matches = await response.json();
      results.textContent = matches.join('\n') || '没有匹配的文件格式。';
    } catch (error) {
      results.textContent = error.message;
    } finally {
      submit.disabled = false;
    }
  }

  form.addEventListener('submit', event => {
    event.preventDefault();
    search();
  });
  search();
})();
