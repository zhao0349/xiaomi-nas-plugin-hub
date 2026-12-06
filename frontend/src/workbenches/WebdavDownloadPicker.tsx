import { useEffect, useState } from 'react';
import { HyperGlassModal } from '../components/HyperGlassModal';
import { resolveWorkbenchRuntimeContext, workbenchApiGet } from '../lib/workbenchClient';
import type { WebdavConnection } from '../lib/pluginWorkbenches';

interface Entry {
  path: string;
  name: string;
  isDir: boolean;
  size: number;
}

export function WebdavDownloadPicker({ connection, onClose, onChoose }: {
  connection: WebdavConnection;
  onClose: () => void;
  onChoose: (path: string, kind: 'directory' | 'file') => void;
}) {
  const [parent, setParent] = useState('/');
  const [entries, setEntries] = useState<Entry[] | null>(null);
  const [error, setError] = useState('');
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    setEntries(null);
    setError('');
    if (!ctx) {
      setError('工作台会话不可用，请重新打开插件。');
      return;
    }
    const query = new URLSearchParams({ connectionId: connection.id, parent });
    void workbenchApiGet<{ entries: Entry[] }>(ctx, `/api/entries?${query}`, { signal: controller.signal })
      .then((res) => {
        if (controller.signal.aborted) return;
        if (res.ok && Array.isArray(res.data?.entries)) setEntries(res.data.entries);
        else setError(res.error || '无法读取该目录，请检查连接授权。');
      });
    return () => controller.abort();
  }, [connection.id, parent, attempt]);

  function browse(path: string) {
    setEntries(null);
    setParent(path);
  }

  return <HyperGlassModal isOpen modalId="webdav-download-picker" title={`浏览 ${connection.name}`}
    subtitle={parent} onClose={onClose} closeAriaLabel="关闭远程文件选择器"
    triggerElementId="webdav-select-remote-dir-btn"
    footer={() => <>
      {parent !== '/' && <button className="hg-btn" onClick={() => browse(parent.slice(0, parent.lastIndexOf('/')) || '/')}>上一级</button>}
      <button className="hg-btn hg-btn-primary" disabled={!entries} onClick={() => onChoose(parent, 'directory')}>选择整个目录</button>
    </>}>
    <div className="hg-workbench-stack">
      {error ? <div role="alert" className="hg-modal-danger-box">{error} <button className="hg-btn hg-btn-sm" onClick={() => setAttempt((n) => n + 1)}>重试</button></div>
        : !entries ? <p role="status">正在读取文件列表…</p>
          : !entries.length ? <p>这个目录中没有文件。</p> : null}
      {entries?.map((entry) => <button className="hg-btn" key={entry.path} type="button"
        style={{ width: '100%', whiteSpace: 'normal', overflowWrap: 'anywhere', justifyContent: 'space-between', textAlign: 'left' }}
        onClick={() => entry.isDir ? browse(entry.path) : onChoose(entry.path, 'file')}>
        <span>{entry.name}</span><small>{entry.isDir ? '打开目录' : '选择文件'}</small>
      </button>)}
    </div>
  </HyperGlassModal>;
}
