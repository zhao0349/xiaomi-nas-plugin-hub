import { useEffect, useRef, useState, type HTMLAttributes, type ReactNode } from 'react';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';

export function useNvrFullscreen() {
  const [stage, stageRef] = useState<HTMLDivElement | null>(null);
  const [mode, setMode] = useState<'inline' | 'native' | 'window'>('inline');
  const win = stage?.ownerDocument.defaultView;
  const touch = !!win && (win.navigator.maxTouchPoints > 0 || win.matchMedia('(any-pointer: coarse)').matches);

  useEffect(() => {
    if (!stage) return;
    // The Xiaomi desktop shell virtualizes getRootNode(); the stage itself still matches :fullscreen.
    const sync = () => setMode(stage.matches(':fullscreen') ? 'native' : 'inline');
    stage.addEventListener('fullscreenchange', sync);
    return () => stage.removeEventListener('fullscreenchange', sync);
  }, [stage]);

  useEffect(() => {
    if (!stage || mode !== 'window') return;
    // The top layer escapes the clipping and stacking of an embedded workbench without moving its video.
    if (stage.showPopover) {
      stage.setAttribute('popover', 'manual');
      try { stage.showPopover(); }
      catch { stage.removeAttribute('popover'); }
    }
    const escape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setMode('inline');
    };
    stage.ownerDocument.addEventListener('keydown', escape);
    return () => {
      stage.ownerDocument.removeEventListener('keydown', escape);
      stage.removeAttribute('popover');
    };
  }, [stage, mode]);

  useEffect(() => {
    if (!win || !touch || mode !== 'native') return;
    const orientation = win.screen.orientation as (ScreenOrientation & {
      lock?: (direction: 'landscape') => Promise<void>;
    }) | undefined;
    if (!orientation?.lock) return;
    let active = true;
    let locked = false;
    void orientation.lock('landscape').then(() => {
      locked = true;
      if (!active && !stage?.matches(':fullscreen')) orientation.unlock();
    }).catch(() => { /* The portrait layout also works with rotation locked. */ });
    return () => {
      active = false;
      if (locked) orientation.unlock();
    };
  }, [stage, win, touch, mode]);

  async function toggleFullscreen() {
    if (!stage) return;
    if (mode === 'window') { setMode('inline'); return; }
    const doc = stage.ownerDocument;
    if (mode === 'native') {
      if (stage.matches(':fullscreen')) {
        try { await doc.exitFullscreen(); }
        catch { /* The browser may have handled Escape first. */ }
      }
      return;
    }
    if (doc.fullscreenEnabled && stage.requestFullscreen) {
      try {
        await stage.requestFullscreen();
        if (stage.matches(':fullscreen')) setMode('native');
        return;
      } catch { /* Embedded browsers may restrict the native API. */ }
    }
    setMode('window');
  }
  return { stageRef, fullscreen: mode !== 'inline', touch, toggleFullscreen };
}

type StageProps = HTMLAttributes<HTMLDivElement> & {
  controls: ReturnType<typeof useNvrFullscreen>;
  paused: boolean;
  showInlinePlay?: boolean;
  onTogglePlayback: () => void;
  children: ReactNode;
};

export function NvrPlayIcon() {
  return <HyperGlassIcon name="play" size={64} className="nvr-stage-play-icon" />;
}

export function NvrFullscreenStage({ controls, paused, showInlinePlay, onTogglePlayback, children, className = '',
  ...inlineProps }: StageProps) {
  const { stageRef, fullscreen, toggleFullscreen, touch } = controls;
  const gesture = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (fullscreen) gesture.current?.focus({ preventScroll: true });
  }, [fullscreen]);
  return <div {...inlineProps} {...(fullscreen && {
    onClick: undefined, onKeyDown: undefined, role: undefined, tabIndex: undefined,
    'aria-label': undefined, 'aria-pressed': undefined,
  })} ref={stageRef}
    className={`hg-nvr-stage-box ${className}${fullscreen ? ' is-nvr-fullscreen' : ''}${touch ? ' is-nvr-touch' : ''}`}>
    <div className="nvr-fullscreen-frame">
      {children}
      {fullscreen ? <>
        <button type="button" className="nvr-fullscreen-gesture" aria-label={paused ? '播放' : '暂停'}
          ref={gesture} onClick={onTogglePlayback}>
          {paused && <NvrPlayIcon />}
        </button>
        {paused && <button type="button" className="nvr-fullscreen-exit" aria-label="退出全屏"
          onClick={() => void toggleFullscreen()}>
          <HyperGlassIcon name="fullscreen-exit" size={28} className="nvr-exit-underlay" />
          <HyperGlassIcon name="fullscreen-exit" size={28} />
        </button>}
      </> : paused && showInlinePlay && (
        <button type="button" className="nvr-inline-play" aria-label="播放" onClick={onTogglePlayback}>
          <NvrPlayIcon />
        </button>
      )}
    </div>
  </div>;
}
