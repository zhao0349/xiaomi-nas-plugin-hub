import { useEffect, useId, useRef, useState } from 'react';
import {
  FolderBrowserModal,
  type FolderCreateSubfolderResponse,
} from '../../components/FolderBrowserModal';
import { inferStorageRootPath, normalizeDirectoryPath } from '../../lib/folderBrowserState';
import { useToast } from '../../components/NotificationCenterProvider';
import { HyperGlassSwitch } from '../../components/HyperGlassSwitch';
import { PreferenceGroup, PreferenceRow } from '../../components/PreferenceGroup';
import { mergeDirectoryOptions } from '../../lib/pluginWorkbenches';
import { buildFieldAriaProps } from '../../lib/useFormValidation';
import { post, read, useAction, useRead, type EngineState } from './client';
import { SongloftAccounts } from './accounts';

interface Sources { sources: string[]; includeVideo: boolean }
export interface ScanProgress {
  status: string;
  scanned_files?: number;
  total_files?: number;
  local_song_count?: number;
  failed_files?: number;
  error?: string;
}

export function formatScanFailureMessage(
  scan: ScanProgress | null | undefined,
  scanning: boolean,
): string | null {
  const raw = scan?.failed_files;
  if (typeof raw !== 'number' || !Number.isFinite(raw)) {
    return null;
  }
  const failedFiles = Math.floor(raw);
  if (failedFiles <= 0) {
    return null;
  }
  return scanning
    ? `当前扫描已有 ${failedFiles} 个文件失败，请稍后检查对应音频文件。`
    : `最近一次扫描有 ${failedFiles} 个文件失败，可能因格式不支持或文件损坏，请检查音乐源目录。`;
}

function MusicSources({ config, revision, refresh }: { config: Sources; revision: number; refresh: () => void }) {
  const [folders, setFolders] = useState(config.sources);
  const [video, setVideo] = useState(config.includeVideo);
  const [path, setPath] = useState('');
  const [pathError, setPathError] = useState<string | null>(null);
  const pathInputRef = useRef<HTMLInputElement | null>(null);
  const pathErrorId = useId();
  const [browsing, setBrowsing] = useState(false);
  const [directories, setDirectories] = useState<string[]>([]);
  const [poolRoot, setPoolRoot] = useState('');
  const [loadingDirs, setLoadingDirs] = useState(false);
  const [dirError, setDirError] = useState<string | null>(null);
  const toast = useToast();
  const dirBrowseSeqRef = useRef(0);
  const dirBrowseControllerRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(true);
  const { busy, error, run } = useAction();
  const configKey = JSON.stringify({ sources: config.sources, includeVideo: config.includeVideo });
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      dirBrowseSeqRef.current += 1;
      dirBrowseControllerRef.current?.abort();
      dirBrowseControllerRef.current = null;
    };
  }, []);
  useEffect(() => {
    setFolders(config.sources);
    setVideo(config.includeVideo);
  }, [configKey]); // eslint-disable-line react-hooks/exhaustive-deps
  const scan = useRead<ScanProgress>('library/scan/progress', revision, 4500);
  const scanning = ['scanning','importing','splitting_cue','creating_playlists','cancelling'].includes(scan.data?.status || '');
  const scanFailureMessage = formatScanFailureMessage(scan.data, scanning);
  const changed = video !== config.includeVideo || JSON.stringify(folders) !== JSON.stringify(config.sources);
  const add = (value: string) => {
    if (busy) return;
    const newPath = value.trim().replace(/\/+$/, '');
    if (!newPath) {
      setPathError('请输入有效的音乐源文件夹路径，或点击「浏览」选择目录。');
      pathInputRef.current?.focus();
      return;
    }
    setPathError(null);
    if (folders.includes(newPath)) {
      toast('该文件夹已在列表中。');
    } else {
      setFolders([...folders, newPath]);
    }
    setPath(''); setBrowsing(false);
  };
  const invalidatePendingBrowse = () => {
    dirBrowseSeqRef.current += 1;
    dirBrowseControllerRef.current?.abort();
    dirBrowseControllerRef.current = null;
    if (mountedRef.current) {
      setLoadingDirs(false);
    }
  };
  const handleBrowseDirectories = async (parentPath: string) => {
    dirBrowseControllerRef.current?.abort();
    const controller = new AbortController();
    dirBrowseControllerRef.current = controller;
    const seq = ++dirBrowseSeqRef.current;
    setLoadingDirs(true);
    setDirError(null);
    try {
      const res = await read<{ root?: string; directories?: string[] }>(
        'storage/dirs?parent=' + encodeURIComponent(parentPath),
        controller.signal,
      );
      if (controller.signal.aborted || seq !== dirBrowseSeqRef.current || !mountedRef.current) {
        return;
      }
      const nextDirs = Array.isArray(res.directories) ? res.directories : [];
      const inferredRoot =
        typeof res.root === 'string' && res.root.trim()
          ? normalizeDirectoryPath(res.root)
          : inferStorageRootPath(nextDirs, parentPath);
      if (inferredRoot) {
        setPoolRoot(inferredRoot);
      }
      setDirectories((prev) => mergeDirectoryOptions(prev, nextDirs));
    } catch (err) {
      if (controller.signal.aborted || seq !== dirBrowseSeqRef.current || !mountedRef.current) {
        return;
      }
      setDirError(err instanceof Error && err.message ? err.message : '读取 NAS 存储目录失败');
    } finally {
      if (seq === dirBrowseSeqRef.current && mountedRef.current) {
        setLoadingDirs(false);
      }
    }
  };
  const handleCreateSubfolder = async (
    parentPath: string,
    name: string,
  ): Promise<FolderCreateSubfolderResponse> => {
    try {
      const res = await post<{ path?: string; directories?: string[] }>('storage/dirs', {
        parent: parentPath,
        name,
      });
      if (!res.path) {
        return { ok: false, error: '新建子目录失败' };
      }
      const nextDirs = Array.isArray(res.directories) ? res.directories : [];
      if (mountedRef.current) {
        setDirectories((prev) =>
          mergeDirectoryOptions(prev, nextDirs, { preservePaths: [res.path!] }),
        );
      }
      return { ok: true, path: res.path, directories: nextDirs };
    } catch (err) {
      return {
        ok: false,
        error: err instanceof Error && err.message ? err.message : '新建子目录请求失败',
      };
    }
  };
  const resolvedPoolRoot =
    poolRoot || inferStorageRootPath([...directories, ...folders], '');
  const typedBrowsePath = normalizeDirectoryPath(path.trim());
  const initialBrowsePath =
    resolvedPoolRoot &&
    typedBrowsePath &&
    (typedBrowsePath === resolvedPoolRoot ||
      typedBrowsePath.startsWith(resolvedPoolRoot === '/' ? '/' : `${resolvedPoolRoot}/`))
      ? typedBrowsePath
      : resolvedPoolRoot;
  const save = () => void run(async () => {
    const saved = await post<Partial<Sources>>('library/sources', { sources: folders, includeVideo: video });
    if (Array.isArray(saved?.sources)) {
      setFolders(saved.sources);
    }
    if (typeof saved?.includeVideo === 'boolean') {
      setVideo(saved.includeVideo);
    }
    toast('音乐源已保存。');
    refresh();
  });
  return <section className="sl-card">
    <div className="sl-heading"><h2>媒体库设置</h2><span className="sl-source-count">{folders.length} 个音乐源</span></div>
    <p>小米云和 DLNA 共用曲库、歌单和音乐引擎。扫描以下文件夹及子目录发现的音乐会加入同一曲库。</p>
    {folders.length > 0 && <ul className="sl-sources">{folders.map(folder => <li key={folder}>
      <span className="sl-source-path">{folder}</span><button type="button" className="hg-btn hg-btn-sm" disabled={busy} aria-label={'移除音乐源 ' + folder} onClick={() => setFolders(folders.filter(p => p !== folder))}>移除</button>
    </li>)}</ul>}
    <form className="sl-row" onSubmit={e => { e.preventDefault(); if (!busy) add(path); }}>
      <input
        ref={pathInputRef}
        className="hg-input"
        aria-label="音乐源文件夹路径"
        placeholder="输入文件夹路径，或浏览 NAS"
        value={path}
        disabled={busy}
        {...buildFieldAriaProps({ invalid: Boolean(pathError), errorId: pathErrorId })}
        onChange={e => {
          setPath(e.target.value);
          if (pathError) setPathError(null);
        }}
      />
      <button
        className="hg-btn"
        type="button"
        id="songloft-browse"
        disabled={busy}
        onClick={() => {
          invalidatePendingBrowse();
          setDirError(null);
          setBrowsing(true);
          if (!initialBrowsePath) {
            void handleBrowseDirectories('');
          }
        }}
      >浏览</button>
      <button type="submit" className="hg-btn" disabled={busy}>添加</button>
    </form>
    {pathError && <p id={pathErrorId} role="alert" className="hg-field-hint is-error">{pathError}</p>}
    <PreferenceGroup recessed>
      <PreferenceRow
        htmlFor="songloft-video-track-switch"
        disabled={busy}
        title="收录视频音轨"
        description="将音乐源中带音轨的视频加入曲库，通过音箱播放声音。"
        control={(
          <HyperGlassSwitch
            id="songloft-video-track-switch"
            checked={video}
            disabled={busy}
            onChange={setVideo}
          />
        )}
      />
    </PreferenceGroup>
    <div className="sl-row"><button className="hg-btn hg-btn-primary" type="button" disabled={busy || !changed}
      onClick={save}>保存音乐源</button>
      <button className="hg-btn" type="button" disabled={busy || scanning || !config.sources.length || changed} onClick={() => void run(async () => { await post('library/scan', {}); toast('已提交扫描。'); refresh(); })}>重新扫描</button></div>
    {(error || scan.error || scan.data?.error) && <p role="alert" className="hg-modal-danger-box">{error || scan.error || scan.data?.error}</p>}
    {scanFailureMessage && (
      <p role={scanning ? 'status' : 'alert'} className="hg-modal-warn-box" data-testid="songloft-scan-failed-files">
        {scanFailureMessage}
      </p>
    )}
    {scan.data && <p role="status">{scanning ? `正在扫描 · ${scan.data.scanned_files || 0} / ${scan.data.total_files || 0}` : `曲库共 ${scan.data.local_song_count || 0} 首`}</p>}
    {browsing && (
      <FolderBrowserModal
        modalId="songloft-folders"
        title="选择音乐源文件夹"
        storageLabel="NAS 存储空间"
        directories={directories}
        initialPath={initialBrowsePath}
        rootPath={resolvedPoolRoot || undefined}
        triggerElementId="songloft-browse"
        loadingDirectories={loadingDirs}
        loadError={dirError}
        onBrowseDirectory={handleBrowseDirectories}
        onCreateSubfolder={handleCreateSubfolder}
        onCancel={() => {
          invalidatePendingBrowse();
          setBrowsing(false);
        }}
        onConfirm={(selected) => {
          invalidatePendingBrowse();
          add(selected);
        }}
      />
    )}
  </section>;
}

interface CloudSettingsProps {
  revision: number;
  refresh: () => void;
  refreshDevices: () => void;
  onLogout: (accountId: string) => void;
}

function CloudSettings({ revision, refresh, refreshDevices, onLogout }: CloudSettingsProps) {
  const address = useRead<{ serverUrl: string; suggestedUrls: string[] }>('cloud/settings', revision);
  const savedUrl = address.data?.serverUrl || address.data?.suggestedUrls?.[0] || '';
  const [serverUrl, setServerUrl] = useState(savedUrl);
  const toast = useToast();
  const { busy, error, run } = useAction();
  useEffect(() => setServerUrl(savedUrl), [savedUrl]);
  return <>
    <SongloftAccounts revision={revision} onLogout={onLogout} onRefresh={() => { refresh(); refreshDevices(); }} />
    <div className="sl-form"><h3>NAS 播放地址</h3>
      <p>小米云向音箱发送播放指令，音箱通过这个局域网地址读取 NAS 上的歌曲。</p>
      {address.data && <form className="sl-form" onSubmit={e => {
        e.preventDefault();
        if (busy || !serverUrl.trim()) return;
        void run(async () => {
          await post('settings', { serverUrl: serverUrl.trim() });
          toast('已保存播放地址。');
          refresh();
        });
      }}>
        <label className="sl-field" htmlFor="songloft-address">音箱可访问的 NAS 地址</label>
        <input id="songloft-address" className="hg-input" type="url" required autoCapitalize="none" spellCheck={false}
          value={serverUrl} disabled={busy} list="songloft-addresses" onChange={e => setServerUrl(e.target.value)} placeholder="http://192.168.1.20:18126" />
        <datalist id="songloft-addresses">{address.data.suggestedUrls.map(url => <option key={url} value={url} />)}</datalist>
        <div><button type="submit" className="hg-btn" disabled={busy || !serverUrl.trim()}>保存播放地址</button></div>
      </form>}
      {!address.data && !address.error && <p role="status">正在读取 NAS 播放地址…</p>}
      {(error || address.error) && <p role="alert" className="hg-modal-danger-box">{error || address.error}</p>}
    </div>
  </>;
}

export function SongloftSettings({ state, mode, accountSetup, revision, refresh, refreshDevices, onLogout, openMusic }: CloudSettingsProps & {
  state: EngineState; mode: 'cloud' | 'local'; accountSetup: boolean; openMusic: () => void;
}) {
  const [cloudOpen, setCloudOpen] = useState(accountSetup);
  const cloudSection = useRef<HTMLElement>(null);
  useEffect(() => { if (accountSetup) cloudSection.current?.scrollIntoView({ block: 'start' }); }, [accountSetup]);
  const sources = useRead<Sources>(state.running ? 'library/sources' : null, revision);
  const { busy, error, run } = useAction();
  return <>
    {state.running && (sources.data ? <MusicSources config={sources.data} revision={revision} refresh={refresh} />
      : <section className="sl-card sl-loading"><p role={sources.error ? 'alert' : 'status'}>{sources.error || '正在读取音乐源…'}</p></section>)}
    <section className="sl-card"><div className="sl-heading">
      <div><h2>音乐引擎</h2><p>Songloft · {state.running ? '运行中' : '已停止'}</p></div>
      <button type="button" disabled={busy} className="hg-btn" onClick={() => void run(async () => {
        await post(state.running ? 'engine/stop' : 'engine/start'); refresh(); refreshDevices();
      })}>{state.running ? '停止引擎' : '启动引擎'}</button>
    </div>
    {(error || state.engineError) && <p role="alert" className="hg-modal-danger-box">{error || state.engineError}</p>}</section>
    {state.running && <section className="sl-card" ref={cloudSection}>
      <div className="sl-heading"><div><h2>小米云播放设置</h2><p>小米账号与 NAS 播放地址</p></div>
        <button className="hg-btn" type="button" aria-controls="sl-cloud-options" aria-expanded={cloudOpen}
          onClick={() => setCloudOpen(!cloudOpen)}>{cloudOpen ? '收起' : '展开'}</button></div>
      <div id="sl-cloud-options" className="sl-form" hidden={!cloudOpen}>{cloudOpen && <CloudSettings revision={revision} refresh={refresh} refreshDevices={refreshDevices} onLogout={onLogout} />}</div>
    </section>}
    <div><button type="button" className="hg-btn" onClick={openMusic}>{mode === 'local' ? '返回DLNA播放' : '返回小米云播放'}</button></div>
  </>;
}
