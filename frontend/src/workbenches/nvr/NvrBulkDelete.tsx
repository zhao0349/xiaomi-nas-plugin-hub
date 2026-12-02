import { useEffect, useRef, useState } from 'react';
import { NvrDialogLayer, nvrDialogSurface, type NvrDialogSurface } from './NvrDialogLayer';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { createDemoTimeline, formatClockTime } from '../../lib/nvrState';
import { workbenchApiPost, type WorkbenchRuntimeContext } from '../../lib/workbenchClient';
import { RecordingFilters, filterDate, pad, type RecordingFilter } from './NvrRecordingFilters';
import { MissingCleanupAction, type MissingCleanup } from './NvrMissingCleanup';

const endpoint = '/api/recordings/bulk-delete/';
interface Challenge {
  challengeId: string; nonce: string; issuedAtMs: number; minDelaySec: number; ttlSec: number;
}
type Snapshot = { count: number; challenge: Challenge | null };
function identity({ challengeId, nonce, issuedAtMs }: Challenge) { return { challengeId, nonce, issuedAtMs }; }
function rangeBody(cameraId: string, filter: RecordingFilter) {
  return { cameraId, date: filterDate(filter), ...(filter.useHour && { hour: filter.hour }),
    ...(filter.useHour && filter.useMinute && { minute: filter.minute }) };
}
function demoIds(camera: string, filter: RecordingFilter, hidden: string[]) {
  const date = filterDate(filter);
  const day = createDemoTimeline(camera, date);
  return day.segments.filter(seg => {
    const clock = formatClockTime(seg.startTime, day.deviceTimeZone);
    return !hidden.includes(date + '/' + seg.id) && (!filter.useHour || clock.slice(0, 2) === pad(filter.hour))
      && (!filter.useMinute || clock.slice(3, 5) === pad(filter.minute));
  }).map(seg => seg.id);
}

interface RangeProps {
  cameraId: string; cameraName: string; ctx: WorkbenchRuntimeContext | null; demo: boolean; hiddenDemo: string[];
  filter: RecordingFilter; onClose: () => void;
  onDeleted: (filter: RecordingFilter, count: number, demoIds: string[]) => void;
}

function ConfirmBulkDelete({ cameraId, cameraName, ctx, demo, hiddenDemo, filter, onClose, onDeleted }: RangeProps) {
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [checked, setChecked] = useState(false);
  const [acked, setAcked] = useState(false);
  const [busy, setBusy] = useState<'ack' | 'submit' | ''>('');
  const [error, setError] = useState('');
  const [remaining, setRemaining] = useState(3);
  const consumed = useRef(false);
  useEffect(() => {
    let active = true;
    let challenge: Challenge | null = null;
    let timer: ReturnType<typeof setInterval>;
    const cancel = () => {
      if (!demo && ctx && challenge && !consumed.current) {
        void workbenchApiPost(ctx, endpoint + 'cancel', identity(challenge));
      }
    };
    async function init() {
      let value: Snapshot;
      if (demo) {
        value = { count: demoIds(cameraId, filter, hiddenDemo).length, challenge: {
          challengeId: 'demo', nonce: '', issuedAtMs: Date.now(), minDelaySec: 3, ttlSec: 300 } };
      } else {
        if (!ctx) throw new Error('录像服务不可用');
        const r = await workbenchApiPost<Snapshot>(ctx, endpoint + 'init', rangeBody(cameraId, filter));
        if (!r.ok || !r.data) throw new Error(r.error || '获取删除确认失败');
        value = r.data;
      }
      challenge = value.challenge;
      if (!active) { cancel(); return; }
      setSnapshot(value);
      if (!challenge || !value.count) return;
      const start = performance.now();
      const ready = start + Math.max(3, challenge.minDelaySec) * 1000;
      const expiry = start + challenge.ttlSec * 1000;
      function tick() {
        const now = performance.now();
        setRemaining(Math.max(0, Math.ceil((ready - now) / 1000)));
        if (now >= expiry) {
          clearInterval(timer);
          setError('本次确认已过期，请返回重新核对数量。');
        }
      }
      tick(); timer = setInterval(tick, 200);
    }
    void init().catch(e => { if (active) setError(e instanceof Error ? e.message : '获取删除确认失败'); });
    return () => { active = false; clearInterval(timer); cancel(); };
  }, [cameraId, ctx, demo, hiddenDemo, filter]);

  const challenge = snapshot?.challenge;
  const canSelect = Boolean(challenge && snapshot?.count && !error);
  async function acknowledge(next: boolean) {
    if (!challenge || !canSelect || busy) return;
    if (!next || acked) { setChecked(next); return; }
    if (demo) { setAcked(true); setChecked(true); return; }
    if (!ctx) return;
    setBusy('ack');
    const r = await workbenchApiPost<{ confirmed: boolean }>(ctx, endpoint + 'confirm',
      { ...identity(challenge), confirmed: true });
    if (r.ok && r.data?.confirmed) { setAcked(true); setChecked(true); }
    else setError(r.error || '服务端未能确认勾选，请返回重新核对数量。');
    setBusy('');
  }
  const canSubmit = canSelect && checked && acked && !busy && remaining === 0;
  async function submit() {
    if (!canSubmit || !challenge || !snapshot || consumed.current) return;
    setBusy('submit');
    let count = snapshot.count;
    if (!demo) {
      if (!ctx) return;
      const r = await workbenchApiPost<{ count: number }>(ctx, endpoint + 'submit', identity(challenge));
      if (!r.ok || !r.data) {
        setError(r.error || '删除未完成，请返回重新核对数量。'); setBusy(''); return;
      }
      count = r.data.count;
    }
    consumed.current = true;
    onDeleted(filter, count, demo ? demoIds(cameraId, filter, hiddenDemo) : []);
  }
  const period = !filter.useHour ? '全天' : filter.useMinute
    ? `${pad(filter.hour)}:${pad(filter.minute)} 这一分钟` : `${pad(filter.hour)}:00–${pad(filter.hour)}:59`;
  return <HyperGlassModal isOpen nested modalId="nvr-bulk-confirm" dialogTestId="nvr-bulk-confirm-dialog"
    title="确认批量删除" subtitle={`${cameraName} · ${filterDate(filter)} ${period}（NAS 当地时间）`}
    onClose={onClose} closeDisabled={busy === 'submit'} triggerElementId="nvr-bulk-open-confirm"
    footer={({ onRequestClose }) => <>
      <button className="hg-btn" disabled={busy === 'submit'} onClick={onRequestClose}>取消</button>
      <button className="hg-btn hg-btn-danger" data-testid="nvr-bulk-submit" disabled={!canSubmit} onClick={() => void submit()}>
        {busy === 'submit' ? '正在删除…' : remaining > 0 && canSelect ? `确认删除（${remaining}s）` : '确认删除'}</button>
    </>}>
    {error ? <p className="hg-modal-danger-box" role="alert">{error}</p> : <p className="hg-modal-danger-box" role="status">
      {snapshot ? `本次将删除 ${snapshot.count} 条录像记录。NAS 上的原文件会保留。` : '正在重新核对数量…'}</p>}
    <HyperGlassCheckbox checked={checked} disabled={!canSelect || !!busy} onChange={v => void acknowledge(v)}
      label="我已核对数量，确认从录像管理和历史回放中移除这些记录。" testId="nvr-bulk-ack" />
  </HyperGlassModal>;
}

export function BulkDeleteRecordings(props: Omit<RangeProps, 'onClose'> & { missingCleanup?: MissingCleanup }) {
  const [surface, setSurface] = useState<NvrDialogSurface | null>(null);
  const [range, setRange] = useState<RecordingFilter | null>(null);
  const [confirmCamera, setConfirmCamera] = useState<string | null>(null);
  const [preview, setPreview] = useState<{ cameraId: string; filter: RecordingFilter; count?: number; error?: string } | null>(null);
  const { cameraId, ctx, demo, hiddenDemo } = props;
  const confirming = confirmCamera === cameraId;
  useEffect(() => { setConfirmCamera(null); }, [cameraId]);
  useEffect(() => {
    if (!range || confirming) return;
    const request = new AbortController();
    async function load(filter: RecordingFilter) {
      const scope = { cameraId, filter };
      if (!cameraId) { setPreview({ ...scope, count: 0 }); return; }
      if (demo) { setPreview({ ...scope, count: demoIds(cameraId, filter, hiddenDemo).length }); return; }
      if (!ctx) { setPreview({ ...scope, error: '录像服务不可用' }); return; }
      const r = await workbenchApiPost<{ count: number }>(ctx, endpoint + 'count', rangeBody(cameraId, filter),
        { signal: request.signal });
      if (!request.signal.aborted) setPreview(r.ok && r.data ? { ...scope, count: r.data.count }
        : { ...scope, error: r.error || '读取录像数量失败' });
    }
    void load(range);
    return () => request.abort();
  }, [range, confirming, cameraId, ctx, demo, hiddenDemo]);
  const match = preview?.cameraId === cameraId && preview.filter === range ? preview : null;
  return <>
    <button type="button" className="hg-btn hg-btn-sm" id="nvr-bulk-open" disabled={!cameraId && !props.missingCleanup}
      onClick={e => {
        const next = nvrDialogSurface(e);
        if (!next) return;
        setSurface(next); setPreview(null); setRange(props.filter);
      }}>{props.missingCleanup ? '批量删除与清理' : '批量删除'}</button>
    {range && surface && <NvrDialogLayer surface={surface}><HyperGlassModal isOpen modalId="nvr-bulk-range" dialogTestId="nvr-bulk-range-dialog"
      title="选择批量删除范围" subtitle={`${props.cameraName || '暂无摄像机'} · 按录像开始的 NAS 当地时间筛选`} triggerElementId="nvr-bulk-open"
      coveredByNestedModal={confirming} onClose={() => setRange(null)}
      footer={({ onRequestClose }) => <>
        {props.missingCleanup && <MissingCleanupAction cleanup={props.missingCleanup} onStarted={onRequestClose} />}
        <button className="hg-btn" onClick={onRequestClose}>取消</button>
        <button className="hg-btn hg-btn-danger" id="nvr-bulk-open-confirm" disabled={!(match?.count && match.count > 0)}
          onClick={() => setConfirmCamera(cameraId)}>删除</button>
      </>}>
      <RecordingFilters value={range} onChange={setRange} />
      {match?.error ? <p role="alert" className="hg-modal-danger-box">{match.error}</p> :
        <p role="status" className="hg-field-hint">{match?.count != null ? `匹配 ${match.count} 条录像记录` : '正在统计录像记录…'}</p>}
    </HyperGlassModal>
    {confirming && <ConfirmBulkDelete {...props} filter={range} onClose={() => {
      setPreview(null); setConfirmCamera(null);
    }} onDeleted={(filter, count, ids) => {
      setConfirmCamera(null); setRange(null); props.onDeleted(filter, count, ids);
    }} />}</NvrDialogLayer>}
  </>;
}
