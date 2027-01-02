import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { HyperGlassNumberInput } from '../../../../frontend/src/components/HyperGlassNumberInput';
import { SegmentedControl } from '../../../../frontend/src/components/SegmentedControl';
import { SrOnly } from '../../../../frontend/src/components/SrOnly';
import { selectVisibleNvrPageItems } from '../lib/nvrState';

const pageSizes = [20, 50, 100].map(n => ({ id: String(n), label: String(n) }));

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
  const { compact, items: numbers } = selectVisibleNvrPageItems(page, last, width);
  return <nav className="nvr-archive-pages" aria-label="录像分页">
    <div className="nvr-page-nav">
      <button type="button" className="hg-btn" aria-label="首页" title="首页" disabled={page <= 1} onClick={() => onPage(1)}>«</button>
      <button type="button" className="hg-btn" aria-label="上一页" title="上一页" disabled={page <= 1} onClick={() => onPage(page - 1)}>‹</button>
      <div className="nvr-page-window" ref={bar}>
        {compact ? (
          <span
            className="nvr-page-compact hg-tabular-nums"
            aria-current="page"
          >
            <SrOnly>第 {page} 页，共 {last} 页</SrOnly>
            <span aria-hidden="true">{page} / {last}</span>
          </span>
        ) : (
          numbers.map(n => typeof n === 'number'
            ? <button type="button" key={n} className={'hg-btn' + (page === n ? ' is-current' : '')} disabled={page === n}
                aria-label={`第 ${n} 页`} aria-current={page === n ? 'page' : undefined} onClick={() => onPage(n)}>{n}</button>
            : <span key={n} aria-hidden="true">…</span>)
        )}
      </div>
      <button type="button" className="hg-btn" aria-label="下一页" title="下一页" disabled={page >= last} onClick={() => onPage(page + 1)}>›</button>
      <button type="button" className="hg-btn" aria-label="尾页" title="尾页" disabled={page >= last} onClick={() => onPage(last)}>»</button>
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
