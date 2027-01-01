import React from 'react';
import { DiagnosticsModal } from '../components/DiagnosticsModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { HyperGlassRadio } from '../components/HyperGlassRadio';
import { ModalStackHost } from '../components/ModalStack';
import type { PluginCardBusyAction } from '../components/PluginCard';
import { PluginRequirements } from '../components/PluginRequirements';
import {
  assertNever,
  describeServiceStatus,
  formatInstalledTime,
  formatStorageBytes,
  getResidualCleanOptions,
  getUninstallCleanOptions,
  normalizeServiceStatus,
  type CatalogPackage,
  type PluginCleanMode,
  type PluginServiceAction,
} from '../lib/pluginCardState';
import type { HubStackedModalsController } from './useHubStackedModals';

export interface HubStackedModalsProps {
  controller: HubStackedModalsController;
  packages: CatalogPackage[];
  busyByPluginId: Record<string, Exclude<PluginCardBusyAction, null>>;
  resolveEffectiveBusyAction: (pkgId: string) => PluginCardBusyAction;
  resolveIsExternalPlugin: (pkg: CatalogPackage) => boolean;
  runCleanPluginData: (pkg: CatalogPackage, mode: 'config' | 'all') => Promise<boolean>;
  runPluginMutation: (
    action: 'install' | 'uninstall',
    pkg: CatalogPackage,
    cleanMode?: PluginCleanMode,
  ) => Promise<boolean>;
  onControlService: (pkg: CatalogPackage, action: PluginServiceAction) => void;
}

export const HubStackedModals: React.FC<HubStackedModalsProps> = ({
  controller,
  packages,
  busyByPluginId,
  resolveEffectiveBusyAction,
  resolveIsExternalPlugin,
  runCleanPluginData,
  runPluginMutation,
  onControlService,
}) => {
  return (
    <ModalStackHost
      stack={controller.modalState.stack}
      lastRestoredTriggerId={controller.modalState.lastRestoredTriggerId}
      onPopTop={controller.handlePopTopModal}
      busy={controller.isModalBusy}
      renderBody={({ entry }) => {
        const payload = entry.payload;
        if (!payload) {
          return null;
        }
        if (payload.kind === 'diagnostics') {
          return (
            <DiagnosticsModal
              query={controller.diagnosticsQuery}
              packages={packages}
              loading={controller.diagnosticsLoading || controller.diagnosticsDownloading}
              error={controller.diagnosticsError}
              downloadNotice={controller.diagnosticsDownloadNotice}
              snapshot={controller.diagnosticsSnapshot}
              onQueryChange={controller.changeDiagnosticsQuery}
              requestLogSettings={controller.requestLogSettings}
            />
          );
        }
        const pkg = payload.pkg;
        if (payload.kind === 'info') {
          if (controller.pluginInfoLoading && !controller.pluginInfoDetail) {
            return (
              <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '12px 0' }}>
                <HyperGlassIcon name="spinner" size={18} className="hg-spin" />
                <span>正在统计插件元信息与 /data 受管占用…</span>
              </div>
            );
          }
          if (controller.pluginInfoError && !controller.pluginInfoDetail) {
            return (
              <div className="hg-modal-danger-box" role="alert">
                {controller.pluginInfoError}
              </div>
            );
          }
          const info = controller.pluginInfoDetail;
          if (!info) {
            return null;
          }
          const pluginBusy = resolveEffectiveBusyAction(pkg.id);
          const clearingCache = pluginBusy === 'cache';
          const serviceDesc = describeServiceStatus(info.serviceStatus);
          const normalizedInfoSvc = normalizeServiceStatus(info.serviceStatus);
          const serviceErrorForPkg =
            controller.pluginServiceError && controller.pluginServiceError.pluginId === pkg.id
              ? controller.pluginServiceError.message
              : null;
          const st = info.storage;
          return (
            <div className="hg-plugin-info-wrap" data-testid={`hg-plugin-info-modal-${pkg.id}`}>
              <div className="hg-plugin-info-list">
                <PluginRequirements
                  official={
                    info.status !== 'external' &&
                    (info.signatureStatus === 'official' || (!info.signatureStatus && pkg.sourceId === 'official'))
                  }
                  extension={info.extension || pkg.extension}
                />
                <div className="hg-plugin-info-row">
                  <span>插件名称 / ID</span>
                  <strong className="tabular-nums">
                    {info.name}（{info.id}）
                  </strong>
                </div>
                <div className="hg-plugin-info-row">
                  {info.marketPackageAvailable === false ? (
                    <>
                      <span>{info.installedVersion ? '当前版本' : '记录版本'}</span>
                      <strong className="tabular-nums">{info.installedVersion || info.version}</strong>
                    </>
                  ) : (
                    <>
                      <span>当前版本 / 仓库版本</span>
                      <strong className="tabular-nums">
                        {info.installedVersion || '未安装'} / {info.version}
                      </strong>
                    </>
                  )}
                </div>
                {(info.dataVersion != null || info.storedDataVersion != null) && (
                  <div className="hg-plugin-info-row">
                    <span>数据格式版本</span>
                    <strong className="tabular-nums">
                      {info.dataVersion != null
                        ? `v${info.dataVersion}（兼容 v${info.minDataVersion ?? 1}–v${info.dataVersion}）`
                        : '未声明'}
                      {info.storedDataVersion != null ? ` · 设备留存 v${info.storedDataVersion}` : ''}
                    </strong>
                  </div>
                )}
                <div className="hg-plugin-info-row">
                  <span>安装时间</span>
                  <strong className="tabular-nums">{formatInstalledTime(info.installedAt)}</strong>
                </div>
                <div className="hg-plugin-info-row">
                  <span>安装来源</span>
                  <strong>{info.installSource}</strong>
                </div>
                {info.signerFingerprint && (
                  <div className="hg-plugin-info-row">
                    <span>签名公钥指纹（SHA-256）</span>
                    <code className="hg-info-code">{info.signerFingerprint}</code>
                  </div>
                )}
                <div className="hg-plugin-info-row">
                  <span>运行状态 / 端口</span>
                  <strong className="tabular-nums">
                    {serviceDesc ? (
                      <span
                        className={`hg-status-label hg-tone-${serviceDesc.tone}`}
                        data-service-status={serviceDesc.state}
                      >
                        {serviceDesc.label}
                      </span>
                    ) : (
                      <span>{info.serviceStatus}</span>
                    )}
                    {' · '}端口 {info.port}
                  </strong>
                </div>
                {info.managed && (
                  <>
                    <div className="hg-plugin-service-controls" data-testid={`hg-modal-service-controls-${pkg.id}`}>
                      <button
                        type="button"
                        className="hg-btn hg-btn-glass hg-btn-sm"
                        data-testid={`hg-modal-service-start-${pkg.id}`}
                        disabled={
                          pluginBusy !== null ||
                          normalizedInfoSvc === 'active' ||
                          normalizedInfoSvc === 'reloading' ||
                          normalizedInfoSvc === 'activating'
                        }
                        onClick={() => onControlService(pkg, 'start')}
                      >
                        {pluginBusy === 'start' ? (
                          <>
                            <HyperGlassIcon name="spinner" size={14} className="hg-spin" />
                            <span>启动中…</span>
                          </>
                        ) : (
                          <>
                            <HyperGlassIcon name="play" size={14} />
                            <span>启动</span>
                          </>
                        )}
                      </button>
                      <button
                        type="button"
                        className="hg-btn hg-btn-glass hg-btn-sm"
                        data-testid={`hg-modal-service-stop-${pkg.id}`}
                        disabled={
                          pluginBusy !== null ||
                          normalizedInfoSvc === 'inactive' ||
                          normalizedInfoSvc === 'deactivating'
                        }
                        onClick={() => onControlService(pkg, 'stop')}
                      >
                        {pluginBusy === 'stop' ? (
                          <>
                            <HyperGlassIcon name="spinner" size={14} className="hg-spin" />
                            <span>停止中…</span>
                          </>
                        ) : (
                          <>
                            <HyperGlassIcon name="stop-square" size={14} />
                            <span>停止</span>
                          </>
                        )}
                      </button>
                      <button
                        type="button"
                        className="hg-btn hg-btn-glass hg-btn-sm"
                        data-testid={`hg-modal-service-restart-${pkg.id}`}
                        disabled={pluginBusy !== null}
                        onClick={() => onControlService(pkg, 'restart')}
                      >
                        {pluginBusy === 'restart' ? (
                          <>
                            <HyperGlassIcon name="spinner" size={14} className="hg-spin" />
                            <span>重启中…</span>
                          </>
                        ) : (
                          <>
                            <HyperGlassIcon name="refresh" size={14} />
                            <span>重启</span>
                          </>
                        )}
                      </button>
                    </div>
                    {serviceErrorForPkg && (
                      <div className="hg-plugin-service-error" role="alert">
                        {serviceErrorForPkg}
                      </div>
                    )}
                  </>
                )}
                {info.unixSocket && (
                  <div className="hg-plugin-info-row">
                    <span>Unix Socket</span>
                    <code className="hg-info-code">{info.unixSocket}</code>
                  </div>
                )}
                <div className="hg-plugin-info-row">
                  <span>原生入口投影</span>
                  <strong>
                    {info.nativeProjected
                      ? `已固定${info.nativeProjectionKey ? `（${info.nativeProjectionKey}）` : ''}`
                      : info.nativeProjectionAvailable
                        ? '未固定'
                        : '未启用'}
                  </strong>
                </div>
                {info.installDir && (
                  <div className="hg-plugin-info-row">
                    <span>安装目录</span>
                    <code className="hg-info-code">{info.installDir}</code>
                  </div>
                )}
                {info.dataDirs.length > 0 && (
                  <div className="hg-plugin-info-row">
                    <span>配置与状态目录</span>
                    <code className="hg-info-code">{info.dataDirs.join(', ')}</code>
                  </div>
                )}
              </div>

              {st && (info.managed || st.dataBytes > 0 || st.managedContainer?.present) ? (
                <div className="hg-storage-accordion">
                  <button
                    type="button"
                    className="hg-storage-toggle"
                    data-testid={`hg-storage-toggle-${pkg.id}`}
                    aria-expanded={controller.storageExpanded}
                    onClick={() => controller.setStorageExpanded((prev) => !prev)}
                  >
                    <span>
                      <strong>{info.managed ? '存储占用' : '残留数据占用'}</strong>
                      <span className="hg-storage-sub">点击查看明细</span>
                    </span>
                    <span className="hg-storage-total tabular-nums">
                      <strong>{formatStorageBytes(st.totalBytes)}</strong>
                      <HyperGlassIcon
                        name="chevron-down"
                        size={16}
                        className={controller.storageExpanded ? 'hg-chevron-rotated' : ''}
                      />
                    </span>
                  </button>

                  {controller.storageExpanded && (
                    <div className="hg-storage-breakdown">
                      {info.managed && (
                        <div className="hg-storage-item">
                          <div>
                            <strong>插件本体</strong>
                          </div>
                          <span className="tabular-nums">{formatStorageBytes(st.appBytes)}</span>
                        </div>
                      )}
                      <div className="hg-storage-item">
                        <div>
                          <strong>用户数据（配置与状态）</strong>
                        </div>
                        <span className="tabular-nums">{formatStorageBytes(st.dataBytes)}</span>
                      </div>
                      {(info.managed || st.cacheBytes > 0) && (
                        <div className="hg-storage-item">
                          <div>
                            <strong>缓存</strong>
                          </div>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                            <span className="tabular-nums">{formatStorageBytes(st.cacheBytes)}</span>
                            {info.canClearCache && (
                              <button
                                type="button"
                                className="hg-btn hg-btn-glass hg-btn-sm"
                                data-testid={`hg-clear-cache-btn-${pkg.id}`}
                                disabled={!info.canClearCache || clearingCache || st.cacheBytes <= 0}
                                onClick={() => void controller.handleClearPluginCache(pkg)}
                              >
                                {clearingCache ? (
                                  <>
                                    <HyperGlassIcon name="spinner" size={14} className="hg-spin" />
                                    <span>清理中…</span>
                                  </>
                                ) : (
                                  <>
                                    <HyperGlassIcon name="broom" size={14} />
                                    <span>清理缓存</span>
                                  </>
                                )}
                              </button>
                            )}
                          </div>
                        </div>
                      )}
                      {st.managedContainer && st.managedContainer.present && (
                        <div className="hg-storage-item">
                          <div>
                            <strong>受管容器（{st.managedContainer.name}）</strong>
                          </div>
                          <span className="tabular-nums">
                            {st.managedContainer.sizeText || '运行中/已创建'}
                          </span>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              ) : null}

              <div className="hg-modal-info-box" style={{ marginTop: 10, padding: '10px 12px', fontSize: 12.5 }}>
                {info.externalUserDataNote}
              </div>
            </div>
          );
        }

        if (payload.kind === 'clean-data') {
          const cleanOpts = getResidualCleanOptions(
            pkg.id,
            pkg.residualData,
            resolveIsExternalPlugin(pkg),
          );
          return (
            <div>
              <p style={{ margin: 0, color: 'var(--text-primary)', fontWeight: 500 }}>
                确认清理已卸载插件「{pkg.name}」留在当前 NAS 上的受管目录吗？
              </p>
              {cleanOpts.length === 0 ? (
                <div className="hg-modal-info-box" style={{ marginTop: 10, padding: '10px 12px', fontSize: 12.5 }}>
                  未检测到可清理的残留受管目录。
                </div>
              ) : (
                <>
                  <div
                    role="radiogroup"
                    aria-label="残留数据清理选项"
                    style={{ display: 'flex', flexDirection: 'column', gap: 6, marginTop: 10 }}
                  >
                    {cleanOpts.map((opt) => {
                      const selected = controller.residualCleanMode === opt.mode;
                      const radioId = `clean-data-${pkg.id}-${opt.mode}`;
                      return (
                        <HyperGlassRadio
                          key={opt.mode}
                          id={radioId}
                          name={`clean-data-mode-${pkg.id}`}
                          value={opt.mode}
                          checked={selected}
                          disabled={controller.isModalBusy}
                          onChange={() => controller.setResidualCleanMode(opt.mode)}
                          style={{
                            display: 'flex',
                            alignItems: 'flex-start',
                            gap: 8,
                            padding: '8px 10px',
                            borderRadius: 10,
                            border: selected
                              ? '1px solid rgba(220, 38, 38, 0.55)'
                              : '1px solid var(--border-hairline)',
                            background: selected ? 'var(--status-danger-bg)' : 'transparent',
                            fontSize: 13,
                            lineHeight: 1.45,
                          }}
                          label={
                            <span>
                              <strong
                                style={{
                                  display: 'block',
                                  color: selected ? 'var(--status-danger-text)' : 'var(--text-primary)',
                                  fontWeight: 600,
                                }}
                              >
                                {opt.label}
                              </strong>
                              <span
                                style={{
                                  display: 'block',
                                  fontSize: 12,
                                  color: 'var(--text-secondary)',
                                }}
                              >
                                {opt.description}
                              </span>
                            </span>
                          }
                        />
                      );
                    })}
                  </div>
                  <div className="hg-modal-danger-box" style={{ marginTop: 10, padding: '10px 12px', fontSize: 12.5 }}>
                    <div style={{ fontWeight: 600, color: 'var(--status-danger-text)', marginBottom: 2 }}>
                      不可逆清理提示（用户存储池与容器仍受保护）
                    </div>
                    <div>
                      将移除所选残留受管目录且不可恢复；
                      <strong>/nas/pool0 中的用户文件、现有 Docker 容器/镜像/存储卷及官方小米应用均不受影响</strong>
                      。
                    </div>
                  </div>
                </>
              )}
            </div>
          );
        }

        if (payload.kind !== 'uninstall') {
          return assertNever(payload);
        }
        const cleanOptions = getUninstallCleanOptions(pkg.id, resolveIsExternalPlugin(pkg));
        const isDestructiveClean = controller.uninstallCleanMode !== 'none';
        return (
          <div>
            <p style={{ margin: 0, color: 'var(--text-primary)', fontWeight: 500 }}>
              确认从当前 NAS 卸载受管插件「{pkg.name}」（版本{' '}
              <span className="tabular-nums">{pkg.installedVersion ?? pkg.version}</span>，端口{' '}
              <span className="tabular-nums">{pkg.port}</span>）吗？
            </p>
            <div
              role="radiogroup"
              aria-label="卸载清理选项"
              style={{ display: 'flex', flexDirection: 'column', gap: 6, marginTop: 10 }}
            >
              {cleanOptions.map((opt) => {
                const selected = controller.uninstallCleanMode === opt.mode;
                const radioId = `uninstall-clean-${pkg.id}-${opt.mode}`;
                return (
                  <HyperGlassRadio
                    key={opt.mode}
                    id={radioId}
                    name={`uninstall-clean-mode-${pkg.id}`}
                    value={opt.mode}
                    checked={selected}
                    disabled={controller.isModalBusy}
                    onChange={() => controller.setUninstallCleanMode(opt.mode)}
                    style={{
                      display: 'flex',
                      alignItems: 'flex-start',
                      gap: 8,
                      padding: '8px 10px',
                      borderRadius: 10,
                      border: selected
                        ? opt.destructive
                          ? '1px solid rgba(220, 38, 38, 0.55)'
                          : '1px solid var(--accent-primary, #2563eb)'
                        : '1px solid var(--border-hairline)',
                      background: selected
                        ? opt.destructive
                          ? 'var(--status-danger-bg)'
                          : 'var(--surface-recessed)'
                        : 'transparent',
                      fontSize: 13,
                      lineHeight: 1.45,
                    }}
                    label={
                      <span>
                        <strong
                          style={{
                            display: 'block',
                            color:
                              selected && opt.destructive
                                ? 'var(--status-danger-text)'
                                : 'var(--text-primary)',
                            fontWeight: 600,
                          }}
                        >
                          {opt.label}
                        </strong>
                        <span
                          style={{
                            display: 'block',
                            fontSize: 12,
                            color: 'var(--text-secondary)',
                          }}
                        >
                          {opt.description}
                        </span>
                      </span>
                    }
                  />
                );
              })}
            </div>
            <div
              className={isDestructiveClean ? 'hg-modal-danger-box' : 'hg-modal-info-box'}
              style={{ marginTop: 10, padding: '10px 12px', fontSize: 12.5 }}
            >
              <div
                style={{
                  fontWeight: 600,
                  color: isDestructiveClean ? 'var(--status-danger-text)' : 'var(--text-primary)',
                  marginBottom: 2,
                }}
              >
                {isDestructiveClean ? '不可逆清理提示（用户存储池与容器仍受保护）' : '数据与配置保留说明'}
              </div>
              <div>
                {isDestructiveClean ? (
                  <>
                    将同时移除所选插件可控配置/状态目录且不可恢复；
                    <strong>
                      /nas/pool0 中的用户文件、现有 Docker 容器/镜像/存储卷及官方小米应用均不受影响
                    </strong>
                    。
                  </>
                ) : (
                  <>
                    卸载操作仅停止并移除本插件的程序运行目录、systemd 服务单元与反向代理配置；
                    <strong>
                      您在 NAS 上的历史采样记录、下载文件、同步任务、断点与账号配置将完整保留
                    </strong>
                    ，后续重新安装时可无缝恢复。
                  </>
                )}
              </div>
            </div>
          </div>
        );
      }}
      renderFooter={({ entry, onRequestClose }) => {
        const payload = entry.payload;
        if (!payload) {
          return null;
        }
        if (payload.kind === 'diagnostics') {
          return (
            <>
              <button
                type="button"
                data-autofocus="true"
                className="hg-btn hg-btn-glass"
                disabled={controller.diagnosticsLoading || controller.diagnosticsDownloading}
                onClick={onRequestClose}
              >
                关闭
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-glass"
                disabled={
                  controller.diagnosticsLoading ||
                  controller.diagnosticsDownloading ||
                  !controller.diagnosticsSnapshot
                }
                onClick={() => void controller.handleCopyDiagnostics()}
              >
                <HyperGlassIcon name="copy" size={15} />
                <span>复制当前页 JSON</span>
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                data-testid="hg-diagnostics-download-btn"
                disabled={
                  controller.diagnosticsLoading ||
                  controller.diagnosticsDownloading ||
                  !controller.diagnosticsSnapshot
                }
                onClick={() => void controller.handleDownloadDiagnostics()}
              >
                <HyperGlassIcon
                  name={controller.diagnosticsDownloading ? 'spinner' : 'download-install'}
                  size={15}
                  className={controller.diagnosticsDownloading ? 'hg-spin' : ''}
                />
                <span>{controller.diagnosticsDownloading ? '准备下载中…' : '下载诊断 ZIP'}</span>
              </button>
            </>
          );
        }
        const pkg = payload.pkg;
        if (payload.kind === 'info') {
          return (
            <button
              type="button"
              data-autofocus="true"
              className="hg-btn hg-btn-primary"
              disabled={busyByPluginId[pkg.id] === 'cache'}
              onClick={onRequestClose}
            >
              关闭
            </button>
          );
        }
        if (payload.kind === 'clean-data') {
          const cleaning = busyByPluginId[pkg.id] === 'clean_data';
          const cleanOpts = getResidualCleanOptions(
            pkg.id,
            pkg.residualData,
            resolveIsExternalPlugin(pkg),
          );
          return (
            <>
              <button
                type="button"
                data-autofocus="true"
                className="hg-btn hg-btn-glass"
                disabled={cleaning}
                onClick={onRequestClose}
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-danger-solid"
                disabled={cleaning || cleanOpts.length === 0}
                onClick={async () => {
                  const ok = await runCleanPluginData(pkg, controller.residualCleanMode);
                  if (ok) {
                    controller.closeStackedModalById(entry.id);
                  }
                }}
              >
                {cleaning ? (
                  <>
                    <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
                    <span>正在清理…</span>
                  </>
                ) : (
                  <>
                    <HyperGlassIcon name="trash-uninstall" size={15} />
                    <span>确认清理</span>
                  </>
                )}
              </button>
            </>
          );
        }
        const uninstalling = busyByPluginId[pkg.id] === 'uninstall';
        return (
          <>
            <button
              type="button"
              data-autofocus="true"
              className="hg-btn hg-btn-glass"
              disabled={uninstalling}
              onClick={onRequestClose}
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-danger-solid"
              disabled={uninstalling}
              onClick={async () => {
                const ok = await runPluginMutation('uninstall', pkg, controller.uninstallCleanMode);
                if (ok) {
                  controller.setUninstallCleanMode('none');
                  controller.closeStackedModalById(entry.id);
                }
              }}
            >
              {uninstalling ? (
                <>
                  <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
                  <span>正在卸载…</span>
                </>
              ) : (
                <>
                  <HyperGlassIcon name="trash-uninstall" size={15} />
                  <span>{controller.uninstallCleanMode === 'none' ? '确认卸载' : '确认卸载并清理'}</span>
                </>
              )}
            </button>
          </>
        );
      }}
    />
  );
};
