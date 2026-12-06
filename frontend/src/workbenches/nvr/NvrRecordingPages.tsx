import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { HyperGlassNumberInput } from '../../components/HyperGlassNumberInput';
import { SegmentedControl } from '../../components/SegmentedControl';

const pageSizes = [20, 50, 100].map(n => ({ id: String(n), label: String(n) }));

function pageNumbers(page: number, total: number, level: number): (number | string)[] {
  const pages = new Set([1, page, total]);
  if (level >= 1) { pages.add(page - 1); pages.add(page + 1); }
  if (level >= 2) { pages.add(2); pages.add(total - 1); }
  if (level >= 3) { pages.add(page - 2); pages.add(page + 2); }
  const result: (string | number)[] = [];
  let last = 0;
  for (const n of [...pages].filter(n => n > 0 && n <= total).sort((a, b) => a - b)) {
    if (last && n > last + 1) result.push('gap-' + n);
    result.push(n);
    last = n;
  }
  return result;
}

export function RecordingPages({ page, totalPages, total, pageSize, onPage, onSize }: {
  page: number; totalPages: number; total: number; pageSize: number; onPage: (n: number) => void; onSize: (n: number) => void;
}) {
  const bar = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
  const [jump, setJump] = useState(String(page));
  useEffect(() => setJump(String(page)), [page]);
  useLayoutEffect(() => {
    const node = bar.current;
    if (!node) return;
    const measure = () => setWidth(node.clientWidth);
    const ro = new ResizeObserver(measure);
    ro.observe(node); measure(); return () => ro.disconnect();
  }, []);
  const last = Math.max(1, totalPages);
  let numbers = pageNumbers(page, last, 0);
  for (let level = 1; level <= 3; level++) {
    const candidate = pageNumbers(page, last, level);
    const needed = candidate.reduce<number>((n, v) => n + (typeof v === 'number' ? Math.max(32, String(v).length * 9 + 12) : 16), 0)
      + (candidate.length - 1) * 4;
    if (needed > width) break;
    numbers = candidate;
  }
  return <nav className="nvr-archive-pages" aria-label="录像分页">
    <div className="nvr-page-nav">
      <button className="hg-btn" aria-label="首页" title="首页" disabled={page <= 1} onClick={() => onPage(1)}>«</button>
      <button className="hg-btn" aria-label="上一页" title="上一页" disabled={page <= 1} onClick={() => onPage(page - 1)}>‹</button>
      <div className="nvr-page-window" ref={bar}>{numbers.map(n => typeof n === 'number'
        ? <button key={n} className={'hg-btn' + (page === n ? ' is-current' : '')} disabled={page === n}
          aria-label={`第 ${n} 页`} aria-current={page === n ? 'page' : undefined} onClick={() => onPage(n)}>{n}</button>
        : <span key={n} aria-hidden="true">…</span>)}</div>
      <button className="hg-btn" aria-label="下一页" title="下一页" disabled={page >= last} onClick={() => onPage(page + 1)}>›</button>
      <button className="hg-btn" aria-label="尾页" title="尾页" disabled={page >= last} onClick={() => onPage(last)}>»</button>
    </div>
    <div className="nvr-page-options"><span>共 {total} 条 · {totalPages} 页</span>
      <div className="nvr-page-size"><span>每页条数</span>
        <SegmentedControl role="radiogroup" ariaLabel="每页条数" options={pageSizes}
          value={String(pageSize)} onChange={size => onSize(Number(size))} /></div>
      <form onSubmit={e => { e.preventDefault(); const n = Number(jump); if (Number.isInteger(n) && n >= 1 && n <= last) onPage(n); }}>
        <span>跳至 <HyperGlassNumberInput aria-label="跳转页码" required min={1} max={last} stepper={false}
          value={jump} onChange={setJump} /> 页</span> <button className="hg-btn hg-btn-sm" type="submit">跳转</button>
      </form></div>
  </nav>;
}
