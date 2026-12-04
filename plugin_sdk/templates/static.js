// SPDX-License-Identifier: GPL-3.0-only
(() => {
  const form = document.querySelector('form');
  const keyword = form.elements.keyword;
  const results = document.querySelector('#results');
  const formats = ['JPEG · 图片', 'PNG · 图片', 'MP4 · 视频', 'PDF · 文档'];

  function search() {
    const term = keyword.value.trim().toLowerCase();
    const matches = formats.filter(item => item.toLowerCase().includes(term));
    results.textContent = matches.join('\n') || '没有匹配的文件格式。';
  }

  form.addEventListener('submit', event => {
    event.preventDefault();
    search();
  });
  search();
})();
