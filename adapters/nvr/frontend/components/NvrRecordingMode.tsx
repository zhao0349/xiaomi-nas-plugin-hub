import { useCallback, useRef, useState, type PointerEvent } from 'react';
import { AdaptivePicker } from '../../../../frontend/src/components/AdaptivePicker';
import { SegmentedControl } from '../../../../frontend/src/components/SegmentedControl';
import type { NvrCameraItem, NvrMotionSensitivity, NvrRecordingMode } from '../lib/nvrState';
import { workbenchApiPost, type WorkbenchRuntimeContext } from '../../../../frontend/src/lib/workbenchClient';
import { NvrDialogLayer, nvrDialogSurface, type NvrDialogSurface } from './NvrDialogLayer';
import { usePickerPosition } from '../../../../frontend/src/components/usePickerPosition';

const options = [
  { value: 'continuous', label: '持续录像', description: '在录像时段内持续保存' },
  { value: 'motion', label: '画面变动录像', description: '保留变动前 10 秒，变动结束后继续录制 30 秒' },
] as const;
const levels = [{ id: 'low', label: '低' }, { id: 'medium', label: '中' }, { id: 'high', label: '高' }] as const;
type Setting = { recordingMode: NvrRecordingMode; motionSensitivity: NvrMotionSensitivity };

function Sensitivity({ value, onChange, busy }: {
  value: NvrMotionSensitivity; onChange: (value: NvrMotionSensitivity) => void; busy: boolean;
}) {
  const gesture = useRef<{ id: number; x: number; dragging: boolean } | null>(null);
  const skipClick = useRef(false);
  const [preview, setPreview] = useState<NvrMotionSensitivity | null>(null);
  function levelAt(event: PointerEvent<HTMLDivElement>) {
    const buttons = event.currentTarget.querySelectorAll('button');
    const index = Array.from(buttons).findIndex(button => event.clientX < button.getBoundingClientRect().right);
    return levels[index < 0 ? levels.length - 1 : index].id;
  }
  return <div aria-disabled={busy || undefined} className="nvr-motion-sensitivity">
    <span className="nvr-sensitivity-label">灵敏度</span>
    <div onPointerDown={e => {
      if (!e.isPrimary || e.button !== 0 || busy) return;
      skipClick.current = false;
      gesture.current = { id: e.pointerId, x: e.clientX, dragging: false };
      try {
        (e.target as Element).closest('button')?.setPointerCapture(e.pointerId);
      } catch { /* Synthetic or detached targets can skip capture safely. */ }
    }} onPointerMove={e => {
      const drag = gesture.current;
      if (!drag || drag.id !== e.pointerId || busy) return;
      if (!drag.dragging && Math.abs(e.clientX - drag.x) >= 5) {
        drag.dragging = true;
      }
      if (drag.dragging) setPreview(levelAt(e));
    }} onPointerCancel={() => { gesture.current = null; setPreview(null); }} onPointerUp={e => {
      if (gesture.current?.id !== e.pointerId) return;
      if (gesture.current.dragging) { skipClick.current = true; onChange(levelAt(e)); }
      gesture.current = null; setPreview(null);
    }} onClickCapture={e => {
      if (skipClick.current && e.detail) { e.preventDefault(); e.stopPropagation(); skipClick.current = false; }
    }}>
      <SegmentedControl role="radiogroup" ariaLabel="画面变动灵敏度" options={levels}
        value={preview ?? value} onChange={next => { if (!busy) onChange(next as NvrMotionSensitivity); }} />
    </div>
  </div>;
}

export function NvrRecordingModePicker({ camera, ctx, disabled, onUpdated }: {
  camera: NvrCameraItem; ctx: WorkbenchRuntimeContext | null; disabled: boolean; onUpdated: (cam: NvrCameraItem) => void;
}) {
  const mode = camera.recordingMode ?? 'continuous';
  const rawSensitivity = camera.motionSensitivity;
  const sensitivity: NvrMotionSensitivity = levels.some(level => level.id === rawSensitivity)
    ? (rawSensitivity as NvrMotionSensitivity)
    : 'medium';
  const sensitivityLabel = levels.find(level => level.id === sensitivity)?.label ?? '中';
  const position = usePickerPosition(220);
  const { hide } = position;
  const [surface, setSurface] = useState<NvrDialogSurface | null>(null);
  const [draft, setDraft] = useState(sensitivity);
  const [error, setError] = useState<{ text: string; setting: Setting } | null>(null);
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  const close = useCallback(() => { hide(); setSurface(null); }, [hide]);
  async function save(setting: Setting) {
    if (disabled || pending.current) return;
    if (mode === setting.recordingMode && sensitivity === setting.motionSensitivity) { setError(null); return; }
    pending.current = true; setBusy(true); setError(null);
    try {
      if (!ctx) throw new Error('录像服务不可用');
      const res = await workbenchApiPost<{ camera: NvrCameraItem }>(ctx, '/api/cameras/recording-mode', { cameraId: camera.id, ...setting });
      if (!res.ok || !res.data?.camera) throw new Error(res.error || '保存录像模式失败');
      onUpdated(res.data.camera);
    } catch (err) {
      setError({ text: err instanceof Error ? err.message : '保存录像模式失败', setting });
    } finally { pending.current = false; setBusy(false); }
  }
  return <div ref={position.anchor} className="nvr-mode-picker">
    <AdaptivePicker<NvrRecordingMode> label="录像模式" sheetTitle="选择录像模式" variant="dual-line"
      options={options} value={mode} disabled={disabled} busy={busy} testId={'nvr-mode-' + camera.id}
      triggerLabel={mode === 'motion' ? '画面变动录像 · ' + sensitivityLabel + '灵敏度' : undefined}
      onOpen={(event, mobile) => {
        setDraft(sensitivity);
        if (mobile) setSurface(nvrDialogSurface(event)); else position.show(event);
      }} onClose={close} desktopPosition={position}
      mobileLayer={sheet => surface && <NvrDialogLayer surface={surface} sheet>{sheet}</NvrDialogLayer>}
      optionAccessory={(option, selectMobileDraft) => option === 'motion' && <Sensitivity busy={busy || disabled}
        value={selectMobileDraft ? draft : sensitivity} onChange={level => {
          if (selectMobileDraft) { setDraft(level); selectMobileDraft(); }
          else { close(); void save({ recordingMode: 'motion', motionSensitivity: level }); }
        }} />}
      onChange={next => void save({ recordingMode: next, motionSensitivity: surface ? draft : sensitivity })} />
    {error && <div role="alert" className="nvr-mode-error"><span>{error.text}</span>
      <button type="button" className="hg-btn hg-btn-sm" disabled={busy || disabled}
        onClick={() => void save(error.setting)}>重试</button></div>}
  </div>;
}
