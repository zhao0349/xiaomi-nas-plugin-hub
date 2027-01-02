import marketIcon from '../../../../assets/icons/hub-store.svg?inline';
import { formatVersionTransition } from '../../lib/autoUpdateState';
import {
  formatIgnoreRuleLabel,
  type UnifiedUpdateEntry,
  type UpdateIgnoreMode,
} from '../../lib/updateCenterState';
import { HyperGlassCheckbox } from '../HyperGlassCheckbox';
import { HyperGlassIcon } from '../HyperGlassIcon';
import { UpdateRowMenu } from './UpdateRowMenu';

const HUB_UPGRADE_GUIDANCE_TEXT = '需先更新 Hub 或与 Hub 一并勾选批量更新';

export interface UpdateTargetListSectionProps {
  pendingUpdates: UnifiedUpdateEntry[];
  ignoredItems: UnifiedUpdateEntry[];
  upToDateItems: UnifiedUpdateEntry[];
  eligibleKeys: string[];
  selectedKeys: Set<string>;
  allSelected: boolean;
  someSelected: boolean;
  ignoredOpen: boolean;
  upToDateOpen: boolean;
  activeBatch: boolean;
  batchBusy: boolean;
  reconnectingHub: boolean;
  checkingTargetKey: string | null;
  ignoringTargetKey: string | null;
  focusedRow: React.RefObject<HTMLDivElement | null>;
  iconUrl: (relPath: string) => string;
  onToggleAll: (checked: boolean) => void;
  onToggleOne: (key: string, checked: boolean) => void;
  onToggleIgnoredOpen: () => void;
  onToggleUpToDateOpen: () => void;
  onTriggerRowUpdate: (entry: UnifiedUpdateEntry) => void;
  onCheckSingle: (entry: UnifiedUpdateEntry, triggerElementId: string) => Promise<void>;
  onSetIgnore: (targetKey: string, mode: UpdateIgnoreMode, version?: string) => Promise<void>;
}

export function UpdateTargetListSection({
  pendingUpdates,
  ignoredItems,
  upToDateItems,
  eligibleKeys,
  selectedKeys,
  allSelected,
  someSelected,
  ignoredOpen,
  upToDateOpen,
  activeBatch,
  batchBusy,
  reconnectingHub,
  checkingTargetKey,
  ignoringTargetKey,
  focusedRow,
  iconUrl,
  onToggleAll,
  onToggleOne,
  onToggleIgnoredOpen,
  onToggleUpToDateOpen,
  onTriggerRowUpdate,
  onCheckSingle,
  onSetIgnore,
}: UpdateTargetListSectionProps) {
  const rowLocked = activeBatch || batchBusy || reconnectingHub;

  const renderEntryIcon = (entry: UnifiedUpdateEntry) => {
    if (entry.kind === 'hub') {
      return <img className="hg-uc-icon" src={marketIcon} width={34} height={34} alt="" />;
    }
    const url = entry.item.icon ? iconUrl(entry.item.icon) : '';
    if (!url) {
      return (
        <span className="hg-uc-icon-fallback" aria-hidden="true">
          <HyperGlassIcon name="hub-prism" size={18} />
        </span>
      );
    }
    return <img className="hg-uc-icon" src={url} width={34} height={34} alt="" referrerPolicy="no-referrer" />;
  };

  const renderSourcePill = (entry: UnifiedUpdateEntry) => {
    if (entry.kind === 'hub') {
      return <span className="hg-uc-pill is-official">Hub 本体</span>;
    }
    const isOfficial = entry.item.sourceId === 'official';
    if (entry.item.sourceId === 'manual') {
      return <span className="hg-uc-pill">手动安装</span>;
    }
    return (
      <span className={`hg-uc-pill ${isOfficial ? 'is-official' : 'is-third'}`}>
        {entry.item.sourceName}
      </span>
    );
  };

  return (
    <>
      <section className="hg-uc-section">
        <div className="hg-uc-section-head">
          <div className="hg-uc-section-title">
            {eligibleKeys.length > 0 ? (
              <HyperGlassCheckbox
                id="hg-uc-select-all"
                testId="hg-uc-select-all"
                checked={allSelected}
                indeterminate={someSelected}
                disabled={rowLocked}
                onChange={onToggleAll}
                label={<span>待更新（{pendingUpdates.length}）</span>}
              />
            ) : (
              <span>待更新（{pendingUpdates.length}）</span>
            )}
          </div>
        </div>

        {pendingUpdates.length === 0 ? (
          <div className="hg-uc-empty">所有未忽略的组件均已是最新版本</div>
        ) : (
          <div className="hg-uc-list">
            {pendingUpdates.map((entry) => {
              const key = entry.item.targetKey;
              const fromVer =
                entry.kind === 'hub' ? entry.item.currentVersion : entry.item.installedVersion;
              const toVer = entry.item.latestVersion || fromVer;
              const canSelect = entry.item.eligible && !rowLocked;
              const requiresHubUpgrade =
                entry.kind === 'plugin' && Boolean(entry.item.requiresHubUpgrade);
              const hubReqId = requiresHubUpgrade ? `hg-uc-hub-req-${key}` : undefined;

              return (
                <div
                  key={key}
                  className={`hg-uc-row${!entry.item.eligible ? ' is-disabled' : ''}`}
                  data-testid={`hg-uc-row-${key}`}
                >
                  <div className="hg-uc-check-wrap">
                    <HyperGlassCheckbox
                      id={`hg-uc-check-${key}`}
                      testId={`hg-uc-check-${key}`}
                      ariaLabel={`选择更新 ${entry.item.name}`}
                      checked={selectedKeys.has(key)}
                      disabled={!canSelect}
                      onChange={(checked) => onToggleOne(key, checked)}
                    />
                  </div>
                  {renderEntryIcon(entry)}
                  <div className="hg-uc-row-main">
                    <div className="hg-uc-row-title-line">
                      <span className="hg-uc-row-name">{entry.item.name}</span>
                      {renderSourcePill(entry)}
                      {requiresHubUpgrade && (
                        <span className="hg-uc-pill is-third">需先升 Hub</span>
                      )}
                    </div>
                    <div className="hg-uc-row-sub tabular-nums">
                      {formatVersionTransition(fromVer, toVer)}
                    </div>
                    {requiresHubUpgrade && (
                      <div id={hubReqId} className="hg-uc-row-warn">
                        {HUB_UPGRADE_GUIDANCE_TEXT}
                      </div>
                    )}
                    {entry.item.ineligibleReason && (
                      <div className="hg-uc-row-warn">{entry.item.ineligibleReason}</div>
                    )}
                  </div>
                  <div className="hg-uc-row-actions">
                    {entry.item.eligible && (
                      <button
                        type="button"
                        className="hg-btn hg-btn-primary hg-btn-sm"
                        disabled={rowLocked}
                        aria-disabled={requiresHubUpgrade ? 'true' : undefined}
                        aria-describedby={hubReqId}
                        onClick={() => onTriggerRowUpdate(entry)}
                      >
                        更新
                      </button>
                    )}
                    <UpdateRowMenu
                      entry={entry}
                      section="pending"
                      focusedRow={focusedRow}
                      checkingTargetKey={checkingTargetKey}
                      ignoringTargetKey={ignoringTargetKey}
                      rowLocked={rowLocked}
                      onCheckSingle={onCheckSingle}
                      onSetIgnore={onSetIgnore}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {ignoredItems.length > 0 && (
        <section className="hg-uc-section" data-testid="hg-uc-ignored-section">
          <div className="hg-uc-section-head">
            <button
              type="button"
              className="hg-uc-section-toggle"
              aria-expanded={ignoredOpen}
              onClick={onToggleIgnoredOpen}
            >
              <HyperGlassIcon name={ignoredOpen ? 'chevron-down' : 'chevron-right'} size={14} />
              <span>已忽略（{ignoredItems.length}）</span>
            </button>
          </div>
          {ignoredOpen && (
            <div className="hg-uc-list">
              {ignoredItems.map((entry) => {
                const key = entry.item.targetKey;
                const fromVer =
                  entry.kind === 'hub' ? entry.item.currentVersion : entry.item.installedVersion;
                const latestVer = entry.item.latestVersion;
                return (
                  <div key={key} className="hg-uc-row is-disabled" data-testid={`hg-uc-ignored-${key}`}>
                    {renderEntryIcon(entry)}
                    <div className="hg-uc-row-main">
                      <div className="hg-uc-row-title-line">
                        <span className="hg-uc-row-name">{entry.item.name}</span>
                        <span className="hg-uc-pill is-ignored">
                          {formatIgnoreRuleLabel(entry.item.ignoreRule)}
                        </span>
                      </div>
                      <div className="hg-uc-row-sub tabular-nums">
                        {entry.item.hasUpdate && latestVer
                          ? `当前 ${fromVer} · 远端新版本 ${latestVer}`
                          : `当前版本 ${fromVer}`}
                      </div>
                    </div>
                    <div className="hg-uc-row-actions">
                      {entry.item.canCheck && (
                        <button
                          id={`hg-uc-check-btn-${key}`}
                          type="button"
                          className="hg-btn hg-btn-glass hg-btn-sm"
                          data-testid={`hg-uc-check-btn-${key}`}
                          disabled={checkingTargetKey === key || rowLocked}
                          onClick={() => void onCheckSingle(entry, `hg-uc-check-btn-${key}`)}
                        >
                          检查
                        </button>
                      )}
                      <button
                        type="button"
                        className="hg-btn hg-btn-glass hg-btn-sm"
                        disabled={ignoringTargetKey === key || reconnectingHub}
                        onClick={() => void onSetIgnore(key, 'none')}
                      >
                        取消忽略
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </section>
      )}

      {upToDateItems.length > 0 && (
        <section className="hg-uc-section" data-testid="hg-uc-uptodate-section">
          <div className="hg-uc-section-head">
            <button
              type="button"
              className="hg-uc-section-toggle"
              aria-expanded={upToDateOpen}
              onClick={onToggleUpToDateOpen}
            >
              <HyperGlassIcon name={upToDateOpen ? 'chevron-down' : 'chevron-right'} size={14} />
              <span>已是最新（{upToDateItems.length}）</span>
            </button>
          </div>
          {upToDateOpen && (
            <div className="hg-uc-list">
              {upToDateItems.map((entry) => {
                const key = entry.item.targetKey;
                const curVer =
                  entry.kind === 'hub' ? entry.item.currentVersion : entry.item.installedVersion;
                return (
                  <div key={key} className="hg-uc-row">
                    {renderEntryIcon(entry)}
                    <div className="hg-uc-row-main">
                      <div className="hg-uc-row-title-line">
                        <span className="hg-uc-row-name">{entry.item.name}</span>
                        {renderSourcePill(entry)}
                      </div>
                      <div className="hg-uc-row-sub tabular-nums">当前版本 {curVer}</div>
                      {entry.item.ineligibleReason && (
                        <div className="hg-uc-row-warn">{entry.item.ineligibleReason}</div>
                      )}
                    </div>
                    <div className="hg-uc-row-actions">
                      <UpdateRowMenu
                        entry={entry}
                        section="uptodate"
                        focusedRow={focusedRow}
                        checkingTargetKey={checkingTargetKey}
                        ignoringTargetKey={ignoringTargetKey}
                        rowLocked={rowLocked}
                        onCheckSingle={onCheckSingle}
                        onSetIgnore={onSetIgnore}
                      />
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </section>
      )}
    </>
  );
}
