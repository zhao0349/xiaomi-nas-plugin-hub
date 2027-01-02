import { useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { AdaptivePicker } from '../../../frontend/src/components/AdaptivePicker';
import { HyperGlassCheckbox } from '../../../frontend/src/components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import { HyperGlassRadio } from '../../../frontend/src/components/HyperGlassRadio';
import {
  SegmentedControl,
  SegmentedTabPanel,
} from '../../../frontend/src/components/SegmentedControl';
import {
  scheduleFocusFirstInvalidField,
  useFormValidation,
} from '../../../frontend/src/lib/useFormValidation';
import { post, read, useAction, useRead } from './client';
import { resolveLibraryViewState, type Playlist, type Playlists } from './libraryState';
import { ReorderList, type Move } from './ReorderList';
import { isTrackRowActive, resolveTrackRowState } from './trackRowState';
import type { Playback } from './TransportControls';
import './library-manager.css';

export type { Playlist, Playlists };

interface Track { id: number; title: string; artist: string; album?: string }
interface Results { songs: Track[]; total: number }
interface Props {
  revision: number;
  onChanged: () => void;
  onSelectPlaylist: (id: number) => void;
  onPlay: (playlistId: number, songId?: number) => void;
  canPlay: boolean;
  playback?: Playback | null;
  onToggle?: () => void;
  toggling?: boolean;
  starting?: Record<string, unknown>;
}
type Dialog = 'create' | 'add' | 'rename' | 'delete' | 'remove';
type AddMode = 'empty' | 'pick' | 'source';
const pageSize = 50;

function useTracks(playlistId: number | null, revision: number, candidates = false, editing = false) {
  const [query, setQuery] = useState('');
  const [offset, setOffset] = useState(0);
  const params = new URLSearchParams({ playlistId: String(playlistId), q: query, offset: String(editing ? 0 : offset), limit: String(editing ? 250 : pageSize) });
  if (candidates) params.set('view', 'candidates');
  const path = playlistId === null ? null : 'library/songs?' + params;
  const { data: page, error: pageError } = useRead<Results>(path, revision);
  const [expanded, setExpanded] = useState<{ path: string; page: Results; data: Results | null; error: string } | null>(null);
  const multiple = Boolean(editing && page && page.total > page.songs.length);
  useEffect(() => {
    if (!multiple || !page || !path) {
      setExpanded(null);
      return;
    }
    const controller = new AbortController();
    const collect = async () => {
      const pageQuery = new URLSearchParams(path.split('?')[1]);
      const songs = [...page.songs];
      let total = page.total;
      while (songs.length < total) {
        pageQuery.set('offset', String(songs.length));
        const next = await read<Results>('library/songs?' + pageQuery, controller.signal);
        if (!next.songs.length) break;
        songs.push(...next.songs);
        total = next.total;
      }
      if (!controller.signal.aborted) setExpanded({ path, page, data: { songs, total: songs.length }, error: '' });
    };
    void collect().catch(e => {
      if (!controller.signal.aborted) setExpanded({ path, page, data: null, error: e instanceof Error ? e.message : '读取完整列表失败' });
    });
    return () => controller.abort();
  }, [multiple, page, path]);
  const complete = expanded?.path === path && expanded.page === page ? expanded : null;
  const staleSamePath = Boolean(multiple && !complete && expanded && expanded.path === path && expanded.data);
  const expanding = Boolean(multiple && !complete && !pageError);
  const data = multiple ? (complete ? complete.data : (staleSamePath ? expanded!.data : null)) : page;
  const error = pageError || (multiple && complete?.error) || '';
  useEffect(() => {
    if (data && offset > 0 && offset >= data.total) setOffset(Math.floor(Math.max(0, data.total - 1) / pageSize) * pageSize);
  }, [data, offset]);
  return { data, error, expanding, query, offset, setOffset, search(value: string) { setQuery(value); setOffset(0); } };
}

function TrackSearch({ tracks, disabled = false }: { tracks: ReturnType<typeof useTracks>; disabled?: boolean }) {
  const [input, setInput] = useState(tracks.query);
  useEffect(() => {
    setInput(tracks.query);
  }, [tracks.query]);
  return <form className="sl-row" role="search" onSubmit={e => { e.preventDefault(); tracks.search(input.trim()); }}>
    <input className="hg-input" type="search" aria-label="搜索歌曲" placeholder="搜索歌曲或歌手" value={input} disabled={disabled}
      onChange={e => { setInput(e.target.value); if (!e.target.value) tracks.search(''); }} />
    <button className="hg-btn" disabled={disabled} type="submit">搜索</button>
  </form>;
}

function Pages({ tracks, disabled = false }: { tracks: ReturnType<typeof useTracks>; disabled?: boolean }) {
  const total = tracks.data?.total || 0;
  if (!tracks.offset && total <= pageSize) return null;
  return <div className="sl-row sl-pages">
    <button type="button" className="hg-btn" disabled={disabled || !tracks.offset} onClick={() => tracks.setOffset(tracks.offset - pageSize)}>上一页</button>
    <span>第 {Math.floor(tracks.offset / pageSize) + 1} / {Math.max(1, Math.ceil(total / pageSize))} 页</span>
    <button type="button" className="hg-btn" disabled={disabled || tracks.offset + pageSize >= total} onClick={() => tracks.setOffset(tracks.offset + pageSize)}>下一页</button>
  </div>;
}

function toggleId(ids: number[], id: number) {
  return ids.includes(id) ? ids.filter(value => value !== id) : [...ids, id];
}

function TrackTitle({ track }: { track: Track }) {
  return <span className="sl-song"><strong>{track.title}</strong>{track.artist && <small>{track.artist}</small>}</span>;
}

function LibraryDialog({ kind, list, libraryId, revision, removeIds, onClose, onSaved }: {
  kind: Dialog; list?: Playlist; libraryId?: number | null; revision: number; removeIds: number[];
  onClose: () => void; onSaved: (selectedId?: number) => void;
}) {
  const [name, setName] = useState(kind === 'rename' ? (list?.name ?? '') : '');
  const [addMode, setAddMode] = useState<AddMode>(kind === 'create' ? 'empty' : 'pick');
  const [chosen, setChosen] = useState<number[]>([]);
  const [source, setSource] = useState('');
  const { busy, error, run } = useAction();
  const formRef = useRef<HTMLDivElement | null>(null);
  const errorId = useId();
  const validation = useFormValidation<'name'>();
  const adding = kind === 'create' || kind === 'add';
  const needsName = kind === 'create' || kind === 'rename';
  const restoring = kind === 'add' && Boolean(list?.isLibrary);
  const resolvedLibraryId = libraryId ?? null;
  const tracks = useTracks(adding && addMode === 'pick' ? resolvedLibraryId : null, revision, restoring);
  const sources = useRead<{ sources: string[] }>(adding && addMode === 'source' ? 'library/sources' : null, revision);
  const titles = { create: '新建歌单', add: '添加歌曲', rename: '重命名歌单', delete: '删除歌单', remove: '移除歌曲' };
  const destructive = kind === 'delete' || kind === 'remove';
  const saveLabel = { create: '创建歌单', add: '添加', rename: '保存名称', delete: '删除歌单', remove: '移除歌曲' }[kind];

  function save() {
    validation.setFieldErrors({}, null, false);
    if (needsName && !name.trim()) {
      const msg = '请输入歌单名称';
      validation.setFieldErrors({ name: msg }, msg, true);
      scheduleFocusFirstInvalidField(() => formRef.current);
      return;
    }
    if (adding && addMode === 'pick' && chosen.length === 0) {
      validation.setFormError('请至少选择一首歌曲');
      return;
    }
    if (adding && addMode === 'source' && !source) {
      validation.setFormError('请先选择一个音乐源');
      return;
    }
    void run(async () => {
      let nextId: number | undefined;
      const selection = addMode === 'source' ? { sourcePath: source } : { songIds: chosen };
      switch (kind) {
        case 'create': {
          const result = await post<{ id: number }>('library/playlists/create', {
            name: name.trim(), ...(addMode !== 'empty' ? selection : {}),
          });
          nextId = result.id;
          break;
        }
        case 'add': if (!list) return; await post('library/songs/add', { playlistId: list.id, ...selection }); break;
        case 'rename': if (!list) return; await post('library/playlists/rename', { playlistId: list.id, name: name.trim() }); break;
        case 'delete': if (!list) return; await post('library/playlists/delete', { playlistId: list.id }); nextId = resolvedLibraryId ?? undefined; break;
        case 'remove': if (!list) return; await post('library/songs/remove', { playlistId: list.id, songIds: removeIds }); break;
      }
      onSaved(nextId);
    });
  }

  const modeOptions = [
    ...(kind === 'create' ? [{ id: 'empty', label: '空歌单' }] : []),
    { id: 'pick', label: restoring ? '选择歌曲' : '从曲库选歌' }, { id: 'source', label: '按音乐源添加' },
  ];
  const activeError = validation.formError || error || null;
  return <HyperGlassModal isOpen modalId="sl-library-action" title={titles[kind]} closeDisabled={busy} onClose={onClose}
    footerError={activeError}
    footerErrorId={errorId}
    footer={<><button type="button" className="hg-btn" disabled={busy} onClick={onClose}>取消</button>
      <button type="button" className={`hg-btn ${destructive ? 'hg-btn-danger' : 'hg-btn-primary'}`} disabled={busy} onClick={save}>
        {busy ? '正在保存…' : saveLabel}</button></>}>
    <div ref={formRef} className="sl-library-dialog">
      {needsName && <label className="sl-form sl-field">歌单名称<input className="hg-input" value={name} placeholder="输入歌单名称"
        disabled={busy}
        {...validation.getFieldAriaProps('name', { errorId })}
        onChange={e => {
          setName(e.target.value);
          validation.clearFieldError('name');
        }} /></label>}
      {adding && <>
        <SegmentedControl role="tablist" idPrefix="sl-library-add" ariaLabel="添加歌曲的方式" options={modeOptions} value={addMode}
          onChange={id => {
            if (busy) return;
            const nextMode = id as AddMode;
            setAddMode(nextMode);
            validation.setFormError(null);
            if (nextMode !== 'pick' && tracks.query) {
              tracks.search('');
            }
          }} />
        {modeOptions.map((opt) => (
          <SegmentedTabPanel key={opt.id} idPrefix="sl-library-add" optionId={opt.id} hidden={addMode !== opt.id}>
            {opt.id === 'pick' && addMode === 'pick' && <>
              <TrackSearch tracks={tracks} disabled={busy} />
              <p role="status">已选 {chosen.length} 首</p>
              {tracks.error && <p className="hg-modal-danger-box" role="alert">{tracks.error}</p>}
              {resolvedLibraryId === null ? <p>曲库中还没有歌曲。</p>
                : tracks.data ? tracks.data.songs.length ? <ul className="sl-tracks sl-select-tracks">{tracks.data.songs.map(track => <li key={track.id}>
                <HyperGlassCheckbox
                  checked={chosen.includes(track.id)}
                  disabled={busy}
                  onChange={() => setChosen(ids => toggleId(ids, track.id))}
                  label={<TrackTitle track={track} />}
                />
              </li>)}</ul> : <p>{tracks.query ? '没有找到匹配的歌曲。' : restoring ? '已扫描的歌曲均已在曲库中。' : '曲库中还没有歌曲。'}</p>
                : !tracks.error && <p role="status">正在读取歌曲…</p>}
              <Pages tracks={tracks} disabled={busy} />
            </>}
            {opt.id === 'source' && addMode === 'source' && <>
              {sources.error && <p className="hg-modal-danger-box" role="alert">{sources.error}</p>}
              {sources.data ? sources.data.sources.length ? <fieldset className="sl-source-options" disabled={busy}>
                <legend>选择一个音乐源，加入其中全部歌曲</legend>
                {sources.data.sources.map(path => (
                  <HyperGlassRadio
                    key={path}
                    name="sl-source"
                    value={path}
                    checked={source === path}
                    disabled={busy}
                    onChange={() => setSource(path)}
                    label={path}
                  />
                ))}
              </fieldset> : <p>尚未添加音乐源，请先在设置中选择音乐目录。</p> : !sources.error && <p role="status">正在读取音乐源…</p>}
            </>}
          </SegmentedTabPanel>
        ))}
      </>}
      {kind === 'delete' && list && <p>删除歌单“{list.name}”？曲库中的歌曲和 NAS 上的文件会保留。</p>}
      {kind === 'remove' && list && <p>从“{list.name}”移除选中的 {removeIds.length} 首歌曲？
        {list.isLibrary && '这些歌曲也会从歌单中隐藏，可在曲库的“添加歌曲”中找回。'}NAS 上的文件会保留。</p>}
    </div>
  </HyperGlassModal>;
}

function Tracks({ list, libraryId, playlists, revision, onChanged, onSelectPlaylist, onPlay, canPlay, playback, onToggle, toggling, starting }: Props & { list: Playlist; libraryId: number | null; playlists: Playlist[] }) {
  const [editing, setEditing] = useState(false);
  const [dialog, setDialog] = useState<Dialog | null>(null);
  const [chosen, setChosen] = useState<number[]>([]);
  const [preview, setPreview] = useState<{ original: Results; songs: Track[] } | null>(null);
  const tracks = useTracks(list.id, revision, false, editing);
  const { busy, error, run } = useAction();
  const interactionDisabled = busy || tracks.expanding;
  useEffect(() => {
    if (preview && preview.original !== tracks.data) {
      setPreview(null);
    }
  }, [preview, tracks.data]);
  const songs = preview && preview.original === tracks.data ? preview.songs : tracks.data?.songs;
  const startingHere = starting?.playlistId === list.id;

  function reorder(move: Move) {
    if (!tracks.data || !songs || interactionDisabled) return;
    const snapshot = tracks.data;
    const track = songs.find(item => item.id === move.songId);
    const ordered = songs.filter(item => item.id !== move.songId);
    const anchor = ordered.findIndex(item => item.id === (move.beforeId ?? move.afterId));
    if (!track || anchor === -1) return;
    ordered.splice(anchor + (move.afterId !== undefined ? 1 : 0), 0, track);
    void run(async () => {
      setPreview({ original: snapshot, songs: ordered });
      try {
        await post('library/songs/move', { playlistId: list.id, ...move });
        onChanged();
      } catch (cause) {
        setPreview(null);
        throw cause;
      }
    });
  }

  return <>
    <div className="sl-library-controls">
        <AdaptivePicker variant="dual-line" label="当前列表" sheetTitle="选择列表" value={String(list.id)}
          options={playlists.map(item => ({ value: String(item.id), label: item.name, description: `${item.count} 首歌曲` }))}
          onChange={id => onSelectPlaylist(Number(id))} />
        <div className="sl-row">
        <button type="button" className="hg-btn" disabled={interactionDisabled} aria-pressed={editing} onClick={() => { setEditing(!editing); setChosen([]); }}>
          {editing ? '完成编辑' : '编辑列表'}</button>
        <button type="button" className="hg-btn hg-btn-primary" disabled={!canPlay || !list.count} onClick={() => onPlay(list.id)}>
          <HyperGlassIcon name="play" size={16} />{startingHere && !starting?.songId ? '正在点播…' : '播放全部'}</button>
      </div>
    </div>
    {editing && <div className="sl-row sl-edit-tools">
      <button type="button" className="hg-btn hg-btn-sm" disabled={interactionDisabled} onClick={() => setDialog('add')}>添加歌曲</button>
      <button type="button" className="hg-btn hg-btn-sm" disabled={interactionDisabled || !chosen.length} onClick={() => setDialog('remove')}>
        {chosen.length ? `移除所选（${chosen.length}）` : '移除所选'}</button>
      {!list.isLibrary && <><button type="button" className="hg-btn hg-btn-sm" disabled={interactionDisabled} onClick={() => setDialog('rename')}>重命名</button>
        <button type="button" className="hg-btn hg-btn-sm hg-btn-danger-subtle" disabled={interactionDisabled} onClick={() => setDialog('delete')}>删除歌单</button></>}
    </div>}
    <TrackSearch tracks={tracks} disabled={interactionDisabled} />
    {(error || tracks.error) && <p className="hg-modal-danger-box" role="alert">{error || tracks.error}</p>}
    {songs?.length ? <ReorderList items={songs} editing={editing} disabled={interactionDisabled}
      filtered={Boolean(tracks.query.trim())}
      isActive={track => isTrackRowActive(playback, list, track)}
      onMove={reorder} render={(track, index) => {
        const row = resolveTrackRowState({
          playback, list, track, starting, toggling, canToggle: Boolean(onToggle),
        });
        return <>
          {editing ? (
            <HyperGlassCheckbox
              ariaLabel={`选择《${track.title}》`}
              checked={chosen.includes(track.id)}
              disabled={interactionDisabled}
              onChange={() => setChosen(ids => toggleId(ids, track.id))}
            />
          ) : row.playing ? (
            <span className="sl-number sl-playing-indicator" aria-hidden="true">
              <HyperGlassIcon name="volume-on" size={16} />
            </span>
          ) : <span className="sl-number" aria-hidden="true">{tracks.offset + index + 1}</span>}
          <TrackTitle track={track} />
          <button
            type="button"
            className={`hg-btn hg-btn-sm${row.active ? ' hg-btn-primary sl-track-toggle' : ''}`}
            disabled={!canPlay || row.disabled}
            aria-busy={row.pendingPlay || row.pendingToggle || row.buffering || undefined}
            aria-label={row.pendingText ? `${row.pendingText}（${track.title}）` : row.actionLabel}
            onClick={() => {
              if (row.action === 'wait') return;
              if (row.action === 'toggle' && onToggle) onToggle();
              else onPlay(list.id, track.id);
            }}
          >
            {row.pendingText || <HyperGlassIcon name={row.actionIcon} size={16} />}
          </button>
        </>;
      }} /> : tracks.data ? <p>{tracks.query ? '没有找到匹配的歌曲。' : '列表中还没有歌曲。'}</p>
      : !tracks.error && <p role="status">正在读取歌曲…</p>}
    {!editing && <Pages tracks={tracks} disabled={interactionDisabled} />}
    {dialog && <LibraryDialog kind={dialog} list={list} libraryId={libraryId} revision={revision} removeIds={chosen}
      onClose={() => setDialog(null)} onSaved={id => { setDialog(null); setChosen([]); if (id !== undefined) onSelectPlaylist(id); onChanged(); }} />}
  </>;
}

export function LibraryManager({ current, data, error, ...props }: Props & { current?: Playlist; data: Playlists | null; error: string }) {
  const { revision, onSelectPlaylist } = props;
  const [creating, setCreating] = useState(false);
  const viewState = resolveLibraryViewState(data, current, error);

  let content: ReactNode = null;
  if (viewState === 'populated' && current && data) {
    content = <Tracks key={current.id} {...props} list={current} libraryId={data.libraryId ?? null} playlists={data.playlists} />;
  } else if (viewState === 'empty') {
    content = <p>曲库中还没有歌单，请先在设置中扫描音乐目录或点击“新建歌单”创建。</p>;
  } else if (viewState === 'loading') {
    content = <p role="status">正在读取曲库…</p>;
  }

  return <section className="sl-card sl-library">
    <div className="sl-heading"><h2>曲库与歌单</h2>
      <button className="hg-btn" disabled={!data} onClick={() => setCreating(true)}><HyperGlassIcon name="plus" size={16} />新建歌单</button></div>
    {error && <p className="hg-modal-danger-box" role="alert">{error}</p>}
    {content}
    {creating && data && <LibraryDialog kind="create" list={current} libraryId={data.libraryId ?? null} revision={revision} removeIds={[]}
      onClose={() => setCreating(false)} onSaved={id => { setCreating(false); if (id !== undefined) onSelectPlaylist(id); props.onChanged(); }} />}
  </section>;
}
