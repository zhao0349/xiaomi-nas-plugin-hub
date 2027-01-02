import { useRef, useState, type ReactNode } from 'react';
import { useMenuKeyboard } from '../../lib/useMenuKeyboard';
import type { UnifiedUpdateEntry, UpdateIgnoreMode } from '../../lib/updateCenterState';
import { HyperGlassIcon } from '../HyperGlassIcon';

function UpdateRowMenuContainer({
  focusedRow,
  children,
}: {
  focusedRow: React.RefObject<HTMLDivElement | null>;
  children: (menu: ReturnType<typeof useMenuKeyboard>, open: boolean) => ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const wrap = useRef<HTMLDivElement | null>(null);
  const menu = useMenuKeyboard(open, setOpen, wrap);
  return (
    <div
      className="hg-card-menu-wrap"
      ref={wrap}
      onFocus={(event) => {
        focusedRow.current = event.currentTarget;
      }}
      onBlur={(event) => {
        if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget as Node)) {
          focusedRow.current = null;
        }
        menu.onBlur(event);
      }}
    >
      {children(menu, open)}
    </div>
  );
}

export interface UpdateRowMenuProps {
  entry: UnifiedUpdateEntry;
  section: 'pending' | 'ignored' | 'uptodate';
  focusedRow: React.RefObject<HTMLDivElement | null>;
  checkingTargetKey: string | null;
  ignoringTargetKey: string | null;
  rowLocked: boolean;
  onCheckSingle: (entry: UnifiedUpdateEntry, triggerElementId: string) => Promise<void>;
  onSetIgnore: (targetKey: string, mode: UpdateIgnoreMode, version?: string) => Promise<void>;
}

export function UpdateRowMenu({
  entry,
  section,
  focusedRow,
  checkingTargetKey,
  ignoringTargetKey,
  rowLocked,
  onCheckSingle,
  onSetIgnore,
}: UpdateRowMenuProps) {
  const key = entry.item.targetKey;
  const rowBusy = checkingTargetKey === key || ignoringTargetKey === key || rowLocked;
  const menuBtnId = `hg-uc-menu-btn-${key}`;
  const targetVer = entry.item.latestVersion;

  return (
    <UpdateRowMenuContainer focusedRow={focusedRow}>
      {(menu, isOpen) => (
        <>
          <button
            id={menuBtnId}
            type="button"
            className="hg-btn hg-btn-glass hg-btn-sm"
            aria-haspopup="menu"
            aria-expanded={isOpen}
            aria-label={`${entry.item.name} 更多操作`}
            data-testid={`hg-uc-menu-btn-${key}`}
            disabled={rowLocked}
            aria-disabled={rowBusy || undefined}
            onClick={() => {
              if (!rowBusy) menu.toggle();
            }}
            onKeyDown={(event) => {
              if (!rowBusy) menu.onTriggerKeyDown(event);
            }}
            aria-controls={isOpen ? `${menuBtnId}-menu` : undefined}
          >
            {checkingTargetKey === key || ignoringTargetKey === key ? (
              <HyperGlassIcon name="spinner" size={14} className="hg-spin" />
            ) : (
              <HyperGlassIcon name="more-horizontal" size={16} />
            )}
          </button>

          {isOpen && (
            <div
              className="hg-card-menu-popover"
              role="menu"
              id={`${menuBtnId}-menu`}
              onKeyDown={menu.onMenuKeyDown}
              aria-label={`${entry.item.name} 操作`}
            >
              {entry.item.canCheck && (
                <button
                  type="button"
                  role="menuitem"
                  tabIndex={-1}
                  className="hg-card-menu-item"
                  disabled={rowBusy}
                  onClick={() => {
                    menu.close();
                    void onCheckSingle(entry, menuBtnId);
                  }}
                >
                  <HyperGlassIcon name="refresh" size={14} />
                  <span>检查更新</span>
                </button>
              )}
              {section === 'ignored' ? (
                <button
                  type="button"
                  role="menuitem"
                  tabIndex={-1}
                  className="hg-card-menu-item"
                  disabled={rowBusy}
                  onClick={() => {
                    menu.close();
                    void onSetIgnore(key, 'none');
                  }}
                >
                  <HyperGlassIcon name="check-circle" size={14} />
                  <span>取消忽略更新</span>
                </button>
              ) : (
                <>
                  {section === 'pending' && targetVer && (
                    <button
                      type="button"
                      role="menuitem"
                      tabIndex={-1}
                      className="hg-card-menu-item"
                      disabled={rowBusy}
                      onClick={() => {
                        menu.close();
                        void onSetIgnore(key, 'version', targetVer);
                      }}
                    >
                      <HyperGlassIcon name="eye-off" size={14} />
                      <span>忽略此版本</span>
                    </button>
                  )}
                  <button
                    type="button"
                    role="menuitem"
                    tabIndex={-1}
                    className="hg-card-menu-item"
                    disabled={rowBusy}
                    onClick={() => {
                      menu.close();
                      void onSetIgnore(key, 'all');
                    }}
                  >
                    <HyperGlassIcon name="eye-off" size={14} />
                    <span>永久忽略更新</span>
                  </button>
                </>
              )}
            </div>
          )}
        </>
      )}
    </UpdateRowMenuContainer>
  );
}
