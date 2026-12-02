import { useRef, useState } from 'react';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import type { NvrCameraItem, NvrRecordingRule } from '../../lib/nvrState';
import { workbenchApiPost, type WorkbenchRuntimeContext } from '../../lib/workbenchClient';
import { NvrDialogLayer, nvrDialogSurface, type NvrDialogSurface } from './NvrDialogLayer';
import { pad, useNvrNumberPicker } from './NvrRecordingFilters';

const weekdays = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
type RuleDraft = Omit<NvrRecordingRule, 'id'> & { id?: string };

function newRule(): RuleDraft {
  return { name: '', weekdays: [1, 2, 3, 4, 5, 6, 7], start: '00:00', end: '24:00' };
}

function invalidRule(rule: RuleDraft) {
  if (!/^[\p{L}\p{N} _-]{1,32}$/u.test(rule.name))
    return '规则名称可使用 1–32 个字母、数字、普通空格、下划线或连字符。';
  if (!rule.weekdays.length) return '请至少选择一个星期。';
  if (rule.start >= rule.end) return '结束时间须晚于开始时间。跨午夜请拆成两条规则，在次日继续。';
  return '';
}

function RuleTime({ label, value, end, onChange }: {
  label: string; value: string; end?: boolean; onChange: (value: string) => void;
}) {
  const NumberPicker = useNvrNumberPicker();
  const [hour, minute] = value.split(':').map(Number);
  return <fieldset className="nvr-rule-time"><legend>{label}</legend>
    <div className="nvr-rule-clock">
      <NumberPicker label={label + '小时'} value={hour} min={0} max={end ? 24 : 23}
        onChange={h => onChange(pad(h) + ':' + pad(h === 24 ? 0 : minute))} />
      <span aria-hidden="true">:</span>
      <NumberPicker label={label + '分钟'} value={minute} min={0} max={59} disabled={hour === 24}
        onChange={m => onChange(pad(hour) + ':' + pad(m))} />
    </div>
  </fieldset>;
}

function RecordingOffNotice() {
  return <p className="hg-nvr-banner is-warn" role="status">该摄像机的录像开关已关闭。可以编辑规则，开启录像后生效。</p>;
}

export function NvrRecordingRules({ camera, demo, ctx, onUpdated }: {
  camera: NvrCameraItem; demo: boolean; ctx: WorkbenchRuntimeContext | null; onUpdated: (camera: NvrCameraItem) => void;
}) {
  const [surface, setSurface] = useState<NvrDialogSurface | null>(null);
  const [draft, setDraft] = useState<RuleDraft | null>(null);
  const [lastRule, setLastRule] = useState<NvrRecordingRule | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const editorTrigger = useRef<HTMLButtonElement>(null);
  const rules = camera.recordingRules ?? [];
  const closeEditor = () => { setDraft(null); setError(''); };
  function edit(rule: RuleDraft, origin: HTMLButtonElement) {
    editorTrigger.current = origin;
    setDraft(rule); setError('');
  }

  async function change(action: 'save' | 'delete', rule: RuleDraft, onDone?: () => void) {
    const name = rule.name.replace(/^ +| +$/g, '');
    if (action === 'save') {
      const reason = invalidRule({ ...rule, name });
      if (reason) { setError(reason); return; }
    }
    setError(''); setBusy(true);
    try {
      let next: NvrCameraItem;
      if (demo) {
        const saved = { ...rule, name, id: rule.id ?? 'rule-' + Date.now() };
        const updated = action === 'delete' ? rules.filter(item => item.id !== rule.id)
          : rule.id ? rules.map(item => item.id === rule.id ? saved : item) : [...rules, saved];
        next = { ...camera, recordingRules: updated };
      } else {
        if (!ctx) throw new Error('录像服务不可用');
        const body = action === 'delete' ? { cameraId: camera.id, id: rule.id } : { ...rule, name, cameraId: camera.id };
        const result = await workbenchApiPost<{ camera: NvrCameraItem }>(ctx, '/api/cameras/recording-rules/' + action, body);
        if (!result.ok || !result.data?.camera) throw new Error(result.error || '更新录像规则失败');
        next = result.data.camera;
      }
      onUpdated(next);
      onDone?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : '更新录像规则失败');
    } finally { setBusy(false); }
  }

  return <>
    <button ref={trigger} type="button" className="hg-btn hg-btn-sm" aria-haspopup="dialog"
      data-testid={'nvr-rules-open-' + camera.id} onClick={e => {
        setError(''); setSurface(nvrDialogSurface(e));
      }}><HyperGlassIcon name="calendar" size={14} />录像规则</button>
    {surface && <NvrDialogLayer surface={surface}>
      <HyperGlassModal isOpen modalId="nvr-rules-list" dialogTestId="nvr-rules-list" title="录像规则" subtitle={camera.name}
        closeAriaLabel="关闭录像规则" triggerRef={trigger} coveredByNestedModal={Boolean(draft || lastRule)} closeDisabled={busy}
        onClose={() => setSurface(null)}>
        {!camera.recordingEnabled && <RecordingOffNotice />}
        <div className="nvr-rule-intro">
          <p className="hg-field-hint">{rules.length ? '在录像时区内，符合任一规则的时段会按所选模式录像。' : '尚无规则。开启录像后，所选模式全天生效。'}</p>
          <button type="button" className="hg-btn hg-btn-sm" disabled={busy} data-testid="nvr-rule-add"
            onClick={e => edit(newRule(), e.currentTarget)}><HyperGlassIcon name="plus" size={14} />新增规则</button>
        </div>
        {rules.length > 0 && <ul className="nvr-rule-list">{rules.map(rule =>
          <li key={rule.id}>
            <div className="nvr-rule-summary"><strong>{rule.name}</strong>
              <span className="hg-field-hint">{rule.weekdays.map(day => weekdays[day - 1]).join('、')} · {rule.start}–{rule.end}</span>
            </div>
            <div className="nvr-rule-actions">
              <button type="button" className="hg-btn hg-btn-sm" aria-label={'编辑 ' + rule.name} disabled={busy}
                onClick={e => edit(rule, e.currentTarget)}>编辑</button>
              <button type="button" className="hg-btn hg-btn-sm hg-btn-danger" aria-label={'删除 ' + rule.name} disabled={busy}
                onClick={e => {
                  if (rules.length > 1) { void change('delete', rule); return; }
                  editorTrigger.current = e.currentTarget;
                  setError(''); setLastRule(rule);
                }}>删除</button>
            </div>
          </li>)}</ul>}
        {!draft && !lastRule && error && <p role="alert" className="hg-modal-danger-box">{error}</p>}
      </HyperGlassModal>
      {lastRule && <HyperGlassModal isOpen nested modalId="nvr-rule-delete-last" title="删除最后一条录像规则？"
        triggerRef={editorTrigger} closeDisabled={busy} onClose={() => { setLastRule(null); setError(''); }}
        footer={({ onRequestClose }) => <>
          <button type="button" className="hg-btn" disabled={busy} onClick={onRequestClose} data-autofocus>取消</button>
          <button type="button" className="hg-btn hg-btn-danger" disabled={busy}
            onClick={() => void change('delete', lastRule, () => setLastRule(null))}>确认删除</button>
        </>}>
        <p>删除「{lastRule.name}」后，{camera.name} 的录像模式将在录像总开关开启时全天生效。</p>
        {error && <p role="alert" className="hg-modal-danger-box">{error}</p>}
      </HyperGlassModal>}
      {draft && <HyperGlassModal isOpen nested modalId="nvr-rule-editor" dialogTestId="nvr-rule-editor"
        title={draft.id ? '编辑录像规则' : '新增录像规则'} triggerRef={editorTrigger} closeDisabled={busy}
        onClose={closeEditor} footer={({ onRequestClose, restoreTriggerFocus }) => <>
          <button type="button" className="hg-btn" disabled={busy} onClick={onRequestClose}>取消</button>
          <button type="button" className="hg-btn hg-btn-primary" disabled={busy} data-testid="nvr-rule-save"
            onClick={() => void change('save', draft, () => { closeEditor(); restoreTriggerFocus(); })}>保存</button>
        </>}>
        {!camera.recordingEnabled && <RecordingOffNotice />}
        <div className="nvr-rule-fields">
          <label className="hg-nvr-form-row"><span className="hg-field-label">规则名称</span>
            <input className="hg-text-input" type="text" value={draft.name} data-autofocus="true"
              onChange={e => setDraft({ ...draft, name: e.target.value })} />
          </label>
          <fieldset className="nvr-rule-days"><legend>星期</legend>
            <div>{weekdays.map((day, i) => <HyperGlassCheckbox key={day} checked={draft.weekdays.includes(i + 1)} label={day}
              onChange={checked => setDraft({ ...draft, weekdays: checked ? [...draft.weekdays, i + 1].sort((a, b) => a - b)
                : draft.weekdays.filter(existing => existing !== i + 1) })} />)}</div>
          </fieldset>
          <div className="nvr-rule-times">
            <RuleTime label="开始时间" value={draft.start} onChange={start => setDraft({ ...draft, start })} />
            <RuleTime label="结束时间" value={draft.end} end onChange={end => setDraft({ ...draft, end })} />
          </div>
          <p className="hg-field-hint">24:00 表示当天结束。跨午夜的时段请拆为两条规则，分别选择当天和次日。</p>
          {error && <p role="alert" className="hg-modal-danger-box">{error}</p>}
        </div>
      </HyperGlassModal>}
    </NvrDialogLayer>}
  </>;
}
