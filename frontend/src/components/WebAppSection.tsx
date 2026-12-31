import { useMenuKeyboard } from '../lib/useMenuKeyboard';
import React, { useEffect, useMemo, useRef, useState } from 'react';
import type { FrontendHostChannel } from '../lib/navigation';
import {
  buildLanDirectUrl,
  filterWebAppCards,
  formatOpenModeLabel,
  isProxyOpenMode,
  type WebAppCardItem,
} from '../lib/webApps';
import { HyperGlassIcon } from './HyperGlassIcon';
import { HyperGlassModal } from './HyperGlassModal';

export interface WebAppSectionProps {
  apps: WebAppCardItem[];
  searchQuery?: string;
  loading: boolean;
  busyKey: string | null;
  hostChannel: FrontendHostChannel;
  hubUrl: (relPath: string) => string;
  onAddCard: (triggerId: string) => void;
  onEditCard: (card: WebAppCardItem, triggerId: string) => void;
  onTogglePin: (card: WebAppCardItem) => Promise<void>;
  onDeleteCard: (card: WebAppCardItem) => Promise<boolean>;
}

interface WebAppCardProps {
  card: WebAppCardItem;
  busy: boolean;
  hostChannel: FrontendHostChannel;
  hubUrl: (relPath: string) => string;
  onEdit: (card: WebAppCardItem, triggerId: string) => void;
  onTogglePin: (card: WebAppCardItem) => Promise<void>;
  onRequestDelete: (card: WebAppCardItem, triggerId: string) => void;
}

function openInNewTab(targetUrl: string): void {
  if (typeof window === 'undefined') {
    return;
  }
  window.open(targetUrl, '_blank', 'noopener,noreferrer');
}

const WebAppCard: React.FC<WebAppCardProps> = ({
  card,
  busy,
  hostChannel,
  hubUrl,
  onEdit,
  onTogglePin,
  onRequestDelete,
}) => {
  const [menuOpen, setMenuOpen] = useState(false);
  const [imgFailed, setImgFailed] = useState(false);
  const menuWrapRef = useRef<HTMLDivElement | null>(null);
  const menuKeys = useMenuKeyboard(menuOpen, setMenuOpen, menuWrapRef);
  const menuTriggerId = `hg-webapp-menu-trigger-${card.key}`;
  const currentHost = typeof window !== 'undefined' ? window.location.hostname : '';
  const lanDirectUrl = buildLanDirectUrl(card, currentHost);
  const proxyPreviewUrl =
    hostChannel === 'lan_browser' && isProxyOpenMode(card.openMode) && card.lanProxyPreviewUrl
      ? hubUrl(card.lanProxyPreviewUrl)
      : null;

  useEffect(() => {
    setImgFailed(false);
  }, [card.iconUrl, card.iconVersion]);


  useEffect(() => {
    if (busy && menuOpen) {
      setMenuOpen(false);
    }
  }, [busy, menuOpen]);

  return (
    <article
      className={`hg-plugin-card hg-webapp-card${menuOpen ? ' is-menu-open' : ''}`}
      data-webapp-key={card.key}
      data-webapp-mode={card.openMode}
    >
      <div className="hg-card-top">
        <div className="hg-plugin-icon-col">
          <div className="hg-plugin-icon-wrap" aria-hidden="true">
            {!imgFailed && card.iconUrl ? (
              <img
                src={hubUrl(card.iconUrl)}
                alt={card.name}
                referrerPolicy="no-referrer"
                className="hg-plugin-icon-img"
                onError={() => setImgFailed(true)}
              />
            ) : (
              <div className="hg-plugin-icon-fallback">
                <HyperGlassIcon name="docker-box" size={24} />
              </div>
            )}
          </div>
          {card.pinned && (
            <div className="hg-plugin-icon-badges">
              <span
                className="hg-pinned-indicator"
                data-testid={`hg-webapp-pinned-${card.key}`}
                role="img"
                aria-label="已固定到原生桌面"
                title="已固定到原生桌面"
              >
                <HyperGlassIcon name="pin" size={13} />
              </span>
            </div>
          )}
        </div>

        <div className="hg-plugin-head-meta">
          <div className="hg-plugin-title-row">
            <h3 className="hg-plugin-title">{card.name}</h3>
            <span className={`hg-status-label ${card.pinned ? 'hg-tone-ok' : 'hg-tone-neutral'}`}>
              {formatOpenModeLabel(card.openMode)}
            </span>
          </div>

          <div className="hg-plugin-kicker">
            <span>原生键 {card.key}</span>
            {card.container?.name ? (
              <>
                <span aria-hidden="true">·</span>
                <span>容器 {card.container.name.replace(/^\/+/, '')}</span>
              </>
            ) : null}
          </div>

          <p className="hg-plugin-summary">
            {card.summary || `${card.target.scheme}://127.0.0.1:${card.target.port}${card.target.entryPath}`}
          </p>
        </div>
      </div>

      <div className="hg-card-version-row">
        <div className="hg-webapp-card-meta">
          <span className="hg-webapp-target-code">
            {card.target.scheme}://127.0.0.1:{card.target.port}
            {card.target.entryPath}
          </span>
        </div>
        <span className="hg-version-text">{card.pinned ? '桌面已固定' : '未固定桌面'}</span>
      </div>

      <div className="hg-card-footer">
        <div className="hg-webapp-actions">
          {proxyPreviewUrl ? (
            <>
              <button
                type="button"
                className="hg-btn hg-btn-primary hg-webapp-primary-btn"
                disabled={busy}
                aria-label={`测试反代打开 ${card.name}`}
                onClick={() => openInNewTab(proxyPreviewUrl)}
              >
                <span>测试反代</span>
                <HyperGlassIcon name="open-external" size={15} />
              </button>
              {lanDirectUrl ? (
                <button
                  type="button"
                  className="hg-btn hg-btn-glass hg-webapp-secondary-btn"
                  disabled={busy}
                  aria-label={`局域网直连打开 ${card.name}`}
                  onClick={() => openInNewTab(lanDirectUrl)}
                >
                  <span>局域网打开</span>
                </button>
              ) : null}
            </>
          ) : lanDirectUrl ? (
            <button
              type="button"
              className="hg-btn hg-btn-primary hg-webapp-primary-btn"
              disabled={busy}
              aria-label={`局域网直连打开 ${card.name}`}
              onClick={() => openInNewTab(lanDirectUrl)}
            >
              <span>局域网打开</span>
              <HyperGlassIcon name="open-external" size={15} />
            </button>
          ) : (
            <button
              id={`hg-webapp-manage-${card.key}`}
              type="button"
              className="hg-btn hg-btn-glass hg-webapp-primary-btn"
              disabled={busy}
              onClick={() => onEdit(card, `hg-webapp-manage-${card.key}`)}
            >
              <HyperGlassIcon name="settings-gear" size={15} />
              <span>查看与编辑</span>
            </button>
          )}

          <div className="hg-card-menu-wrap" ref={menuWrapRef} onBlur={menuKeys.onBlur}>
            <button
              id={menuTriggerId}
              type="button"
              className="hg-btn hg-btn-glass hg-btn-card-more"
              disabled={busy}
              aria-haspopup="menu"
              aria-expanded={menuOpen}
              aria-label={`${card.name} 更多操作`}
              onClick={menuKeys.toggle}
              onKeyDown={menuKeys.onTriggerKeyDown}
              aria-controls={menuOpen ? menuTriggerId + "-menu" : undefined}
            >
              {busy ? (
                <HyperGlassIcon name="spinner" size={16} className="hg-spin" />
              ) : (
                <HyperGlassIcon name="more-horizontal" size={18} />
              )}
            </button>

            {menuOpen && (
              <div
                className="hg-card-menu-popover"
                role="menu"
                id={menuTriggerId + "-menu"}
                onKeyDown={menuKeys.onMenuKeyDown}
                aria-label={`${card.name} 操作菜单`}
              >
                <button
                  type="button"
                  role="menuitem"
                  tabIndex={-1}
                  className="hg-card-menu-item"
                  disabled={busy}
                  onClick={() => {
                    menuKeys.close();
                    void onTogglePin(card);
                  }}
                >
                  <HyperGlassIcon name="pin" size={15} />
                  <span>{card.pinned ? '取消固定原生入口' : '固定到原生入口'}</span>
                </button>
                <button
                  type="button"
                  role="menuitem"
                  tabIndex={-1}
                  className="hg-card-menu-item"
                  disabled={busy}
                  onClick={() => {
                    menuKeys.close();
                    onEdit(card, menuTriggerId);
                  }}
                >
                  <HyperGlassIcon name="settings-gear" size={15} />
                  <span>编辑卡片</span>
                </button>
                <div className="hg-card-menu-divider" role="separator" />
                <button
                  type="button"
                  role="menuitem"
                  tabIndex={-1}
                  className="hg-card-menu-item hg-card-menu-item-danger"
                  disabled={busy}
                  onClick={() => {
                    menuKeys.close();
                    onRequestDelete(card, menuTriggerId);
                  }}
                >
                  <HyperGlassIcon name="trash-uninstall" size={15} />
                  <span>删除卡片</span>
                </button>
              </div>
            )}
          </div>
        </div>
      </div>
    </article>
  );
};

export const WebAppSection: React.FC<WebAppSectionProps> = ({
  apps,
  searchQuery = '',
  loading,
  busyKey,
  hostChannel,
  hubUrl,
  onAddCard,
  onEditCard,
  onTogglePin,
  onDeleteCard,
}) => {
  const [deleteTarget, setDeleteTarget] = useState<{
    card: WebAppCardItem;
    triggerId: string;
  } | null>(null);
  const [deleting, setDeleting] = useState(false);
  const trimmedQuery = searchQuery.trim();
  const visibleApps = useMemo(
    () => filterWebAppCards(apps, searchQuery),
    [apps, searchQuery],
  );

  return (
    <section
      className="hg-webapp-section"
      aria-label="自定义 Docker Web 应用卡片"
      data-testid="webapp-section"
    >
      <div className="hg-webapp-section-head">
        <div className="hg-webapp-heading-group">
          <h2 className="hg-webapp-section-title">自定义 Web 应用卡片</h2>
          <span className="hg-webapp-section-sub tabular-nums">
            {apps.length > 0
              ? trimmedQuery
                ? `匹配 ${visibleApps.length} / ${apps.length} 个入口`
                : `已配置 ${apps.length} 个入口，可按需固定到小米原生桌面`
              : loading
                ? '正在读取已保存的自定义 Web 应用卡片…'
                : '将宿主机第三方 Docker 或本地 Web 服务一键投射到小米原生桌面'}
          </span>
        </div>
        <button
          id="addWebAppCardBtn"
          type="button"
          className="hg-btn hg-btn-glass hg-webapp-add-btn"
          onClick={() => onAddCard('addWebAppCardBtn')}
        >
          <HyperGlassIcon name="plus" size={15} />
          <span>添加 Web 应用卡片</span>
        </button>
      </div>

      {apps.length === 0 ? (
        <div className="hg-webapp-empty-strip" data-testid="webapp-empty-strip">
          <div className="hg-webapp-empty-icon" aria-hidden="true">
            <HyperGlassIcon name="docker-box" size={20} />
          </div>
          <div className="hg-webapp-empty-copy">
            <div className="hg-webapp-empty-title">暂无自定义 Web 应用卡片</div>
            <div className="hg-webapp-empty-desc">
              {loading
                ? '正在读取已保存的自定义 Web 应用卡片…'
                : '点击右上角「添加 Web 应用卡片」，即可自动发现本机 Docker 容器或填写 127.0.0.1 本地端口，支持内置反代与局域网引导双模式。'}
            </div>
          </div>
        </div>
      ) : visibleApps.length === 0 ? (
        <div className="hg-webapp-empty-strip" data-testid="webapp-search-empty-strip">
          <div className="hg-webapp-empty-icon" aria-hidden="true">
            <HyperGlassIcon name="search" size={20} />
          </div>
          <div className="hg-webapp-empty-copy">
            <div className="hg-webapp-empty-title">未找到匹配的自定义 Web 应用卡片</div>
            <div className="hg-webapp-empty-desc">
              当前搜索词「{trimmedQuery}」未匹配到已配置的 {apps.length} 个 Web 应用卡片，可尝试按名称、原生键、简介、端口或容器名搜索。
            </div>
          </div>
        </div>
      ) : (
        <div id="webAppGrid" className="hg-plugin-grid" data-testid="webapp-grid">
          {visibleApps.map((card) => (
            <WebAppCard
              key={card.key}
              card={card}
              busy={busyKey === card.key}
              hostChannel={hostChannel}
              hubUrl={hubUrl}
              onEdit={onEditCard}
              onTogglePin={onTogglePin}
              onRequestDelete={(target, triggerId) =>
                setDeleteTarget({ card: target, triggerId })
              }
            />
          ))}
        </div>
      )}

      {deleteTarget && (
        <HyperGlassModal
          isOpen
          modalId={`webapp-delete-${deleteTarget.card.key}`}
          title={`删除「${deleteTarget.card.name}」卡片？`}
          triggerElementId={deleteTarget.triggerId}
          closeDisabled={deleting}
          onClose={() => {
            if (!deleting) {
              setDeleteTarget(null);
            }
          }}
          footer={({ onRequestClose }) => (
            <>
              <button
                type="button"
                data-autofocus="true"
                className="hg-btn hg-btn-glass"
                disabled={deleting}
                onClick={onRequestClose}
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-danger-solid"
                disabled={deleting}
                onClick={async () => {
                  const targetCard = deleteTarget.card;
                  setDeleting(true);
                  try {
                    const ok = await onDeleteCard(targetCard);
                    if (ok) {
                      setDeleteTarget(null);
                    }
                  } finally {
                    setDeleting(false);
                  }
                }}
              >
                {deleting ? (
                  <>
                    <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
                    <span>正在删除…</span>
                  </>
                ) : (
                  <>
                    <HyperGlassIcon name="trash-uninstall" size={15} />
                    <span>确认删除</span>
                  </>
                )}
              </button>
            </>
          )}
        >
          <p style={{ margin: 0, fontSize: 13.5, color: 'var(--text-secondary)', lineHeight: 1.6 }}>
            删除操作会移除 Hub 中的卡片记录（<code>{deleteTarget.card.key}</code>）、关联图标与小米原生投影入口，使既有的代理会话立即失效。
          </p>
          <div className="hg-modal-info-box">
            <strong>宿主机容器与数据完全不受影响</strong>
            ：底层 Docker 容器、镜像与挂载数据卷均保持原状。
          </div>
        </HyperGlassModal>
      )}
    </section>
  );
};
