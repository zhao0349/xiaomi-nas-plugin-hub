import type { CatalogPackage } from '../../../../frontend/src/lib/pluginCardState';
import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import type { DemoNotificationStore } from './notifications';

export interface AutoUpdateConfig {
  autoUpdateHub: boolean;
  autoUpdatePlugins: boolean;
  includeThirdPartySources: boolean;
}

export interface AutoUpdateHistoryItem {
  timestamp: number;
  targetType: 'plugin';
  targetId: string;
  targetName: string;
  fromVersion: string;
  toVersion: string;
  status: 'succeeded' | 'deferred';
  reason: string;
}

interface BatchUpdateItem {
  targetKey: string;
  targetType: 'hub' | 'plugin';
  targetId: string;
  name: string;
  sourceId: string;
  sourceName: string;
  fromVersion: string;
  toVersion: string;
  status: 'queued' | 'running' | 'waiting_restart' | 'succeeded' | 'failed' | 'skipped' | 'cancelled' | 'interrupted';
  stage: string;
  detail: string;
  percent: number | null;
  progressMode: 'determinate' | 'indeterminate';
  errorCode?: string | null;
  error?: string | null;
  operationId?: string | null;
}

interface BatchUpdateState {
  batchId: string;
  status: 'running' | 'waiting_hub_restart' | 'completed' | 'cancelled' | 'failed';
  createdAt: number;
  updatedAt: number;
  finishedAt: number | null;
  cancelRequested: boolean;
  currentTarget: string | null;
  hubFromVersion: string | null;
  hubTargetVersion: string | null;
  items: BatchUpdateItem[];
}

export function compareSemver(a: string, b: string): number {
  const pa = a.split('.').map((n) => parseInt(n, 10) || 0);
  const pb = b.split('.').map((n) => parseInt(n, 10) || 0);
  const len = Math.max(pa.length, pb.length);
  for (let i = 0; i < len; i += 1) {
    const da = pa[i] ?? 0;
    const db = pb[i] ?? 0;
    if (da !== db) return da < db ? -1 : 1;
  }
  return 0;
}

export class DemoUpdatesStore {
  private hubVersion = '1.6.1';
  private hubLatestVersion = '1.6.2';
  private lastUpdateCheckAt = Math.floor(Date.now() / 1000) - 600;
  private updateIgnores = new Map<string, { mode: 'version' | 'all'; version?: string; ignoredAt: number }>();
  private batchUpdate: BatchUpdateState | null = null;
  private batchTimer: ReturnType<typeof setTimeout> | null = null;
  private autoUpdateConfig: AutoUpdateConfig = {
    autoUpdateHub: false,
    autoUpdatePlugins: false,
    includeThirdPartySources: false,
  };
  private readonly autoUpdateHistory: AutoUpdateHistoryItem[] = [
    {
      timestamp: Math.floor(Date.now() / 1000) - 86400 * 2,
      targetType: 'plugin',
      targetId: 'webdav',
      targetName: 'WebDAV 文件桥',
      fromVersion: '0.2.1',
      toVersion: '0.2.2',
      status: 'succeeded',
      reason: '空闲时段自动更新成功',
    },
    {
      timestamp: Math.floor(Date.now() / 1000) - 86400,
      targetType: 'plugin',
      targetId: 'songloft',
      targetName: '小爱点歌台',
      fromVersion: '0.1.7',
      toVersion: '0.1.8',
      status: 'deferred',
      reason: '小爱音箱正在播放音乐',
    },
  ];

  constructor(private readonly notificationStore: DemoNotificationStore) {}

  reset(): void {
    if (this.batchTimer !== null) {
      clearTimeout(this.batchTimer);
      this.batchTimer = null;
    }
    this.hubVersion = '1.6.1';
    this.hubLatestVersion = '1.6.2';
    this.lastUpdateCheckAt = Math.floor(Date.now() / 1000) - 600;
    this.updateIgnores.clear();
    this.batchUpdate = null;
    this.autoUpdateConfig = {
      autoUpdateHub: false,
      autoUpdatePlugins: false,
      includeThirdPartySources: false,
    };
  }

  getHubVersion(): string {
    return this.hubVersion;
  }

  getAutoUpdateConfig(): AutoUpdateConfig {
    return { ...this.autoUpdateConfig };
  }

  getAutoUpdateHistory(): readonly AutoUpdateHistoryItem[] {
    return this.autoUpdateHistory;
  }

  clearVersionIgnoreOnInstall(pluginId: string, installedVersion: string): void {
    const key = `plugin:${pluginId}`;
    const rule = this.updateIgnores.get(key);
    if (rule && rule.mode === 'version' && rule.version && compareSemver(installedVersion, rule.version) >= 0) {
      this.updateIgnores.delete(key);
    }
  }

  deleteIgnore(key: string): void {
    this.updateIgnores.delete(key);
  }

  applyIgnoreToPackage(pkg: CatalogPackage): CatalogPackage {
    if (!pkg.managed || !pkg.installedVersion) {
      return pkg;
    }
    const rawHasUpdate = compareSemver(pkg.version, pkg.installedVersion) > 0;
    const rule = this.updateIgnores.get(`plugin:${pkg.id}`) ?? null;
    let effectiveRule: { mode: 'version' | 'all'; version?: string; ignoredAt?: number } | null = null;
    let updateIgnored = false;
    if (rule) {
      if (rule.mode === 'all') {
        effectiveRule = { ...rule };
        updateIgnored = rawHasUpdate;
      } else if (rule.mode === 'version' && rule.version) {
        if (rawHasUpdate && compareSemver(pkg.version, rule.version) <= 0) {
          effectiveRule = { ...rule };
          updateIgnored = true;
        } else if (!rawHasUpdate && compareSemver(pkg.installedVersion, rule.version) < 0) {
          effectiveRule = { ...rule };
        }
      }
    }
    if (rawHasUpdate && updateIgnored) {
      return {
        ...pkg,
        status: 'installed',
        statusLabel: '已安装',
        updateIgnored: true,
        rawUpdateAvailable: true,
        ignoreRule: effectiveRule,
      };
    }
    if (effectiveRule) {
      return { ...pkg, ignoreRule: effectiveRule };
    }
    return pkg;
  }

  private buildUpdatesSnapshot(packages: readonly CatalogPackage[]) {
    const hubHasUpdate = compareSemver(this.hubLatestVersion, this.hubVersion) > 0;
    const hubRule = this.updateIgnores.get('hub') ?? null;
    let hubEffectiveRule: { mode: 'version' | 'all'; version?: string; ignoredAt?: number } | null = null;
    let hubIgnored = false;
    if (hubRule) {
      if (hubRule.mode === 'all') {
        hubEffectiveRule = { ...hubRule };
        hubIgnored = true;
      } else if (hubRule.mode === 'version' && hubRule.version) {
        if (hubHasUpdate && compareSemver(this.hubLatestVersion, hubRule.version) <= 0) {
          hubEffectiveRule = { ...hubRule };
          hubIgnored = true;
        } else if (!hubHasUpdate && compareSemver(this.hubVersion, hubRule.version) < 0) {
          hubEffectiveRule = { ...hubRule };
        }
      }
    }

    const plugins = packages
      .filter((pkg) => pkg.managed && Boolean(pkg.installedVersion))
      .map((pkg) => {
        const installedVersion = String(pkg.installedVersion);
        const hasUpdate = compareSemver(pkg.version, installedVersion) > 0;
        const rule = this.updateIgnores.get(`plugin:${pkg.id}`) ?? null;
        let effectiveRule: { mode: 'version' | 'all'; version?: string; ignoredAt?: number } | null = null;
        let ignored = false;
        if (rule) {
          if (rule.mode === 'all') {
            effectiveRule = { ...rule };
            ignored = true;
          } else if (rule.mode === 'version' && rule.version) {
            if (hasUpdate && compareSemver(pkg.version, rule.version) <= 0) {
              effectiveRule = { ...rule };
              ignored = true;
            } else if (!hasUpdate && compareSemver(installedVersion, rule.version) < 0) {
              effectiveRule = { ...rule };
            }
          }
        }
        return {
          targetKey: `plugin:${pkg.id}`,
          id: pkg.id,
          name: pkg.name,
          icon: pkg.icon,
          categoryLabel: pkg.categoryLabel,
          installedVersion,
          latestVersion: pkg.version,
          sourceId: pkg.sourceId || 'official',
          sourceName: pkg.sourceName || '内置第一方源',
          sourceIssue: pkg.sourceIssue ?? null,
          signatureStatus: pkg.signatureStatus ?? 'official',
          hasUpdate,
          ignored: hasUpdate ? ignored : effectiveRule?.mode === 'all',
          ignoreRule: effectiveRule,
          suppressed: false,
          eligible: hasUpdate,
          ineligibleReason: '',
          requiresHubUpgrade: false,
          canCheck: true,
        };
      });

    const badgeCount =
      (hubHasUpdate && !hubIgnored ? 1 : 0) +
      plugins.filter((p) => p.hasUpdate && !p.ignored && p.eligible).length;

    return {
      ok: true,
      checking: false,
      lastCheckedAt: this.lastUpdateCheckAt,
      badgeCount,
      sourceError: null,
      hub: {
        targetKey: 'hub' as const,
        id: 'hub' as const,
        name: 'Hub 本体',
        currentVersion: this.hubVersion,
        latestVersion: hubHasUpdate ? this.hubLatestVersion : this.hubVersion,
        status: hubHasUpdate ? ('available' as const) : ('up_to_date' as const),
        message: '',
        error: null,
        checkedAt: this.lastUpdateCheckAt,
        refreshing: false,
        hasUpdate: hubHasUpdate,
        ignored: hubHasUpdate ? hubIgnored : hubEffectiveRule?.mode === 'all',
        ignoreRule: hubEffectiveRule,
        suppressed: false,
        autoUpdateAllowed: true,
        eligible: hubHasUpdate,
        ineligibleReason: '',
        canCheck: true,
      },
      plugins,
      batch: this.batchUpdate ? structuredClone(this.batchUpdate) : null,
      auto: this.autoUpdateStatus(),
    };
  }

  private pushBatchAggregateNotification(): void {
    const batch = this.batchUpdate;
    if (!batch) return;
    const total = batch.items.length;
    const done = batch.items.filter((it) => it.status === 'succeeded').length;
    const cancelled = batch.items.filter((it) => it.status === 'cancelled').length;
    const active = batch.status === 'running' || batch.status === 'waiting_hub_restart';
    if (active) {
      const cur = batch.items.find((it) => it.status === 'running') ?? batch.items[0];
      this.notificationStore.upsert({
        id: `hub:batch-update:${batch.batchId}`,
        ownerPluginId: 'hub',
        ownerLabel: '插件中心',
        title: `批量更新（${done + 1}/${total}）：${cur?.name || '更新中'}`,
        status: 'running',
        stage: cur?.stage || '正在更新',
        progressMode: batch.status === 'waiting_hub_restart' ? 'indeterminate' : 'determinate',
        percent:
          batch.status === 'waiting_hub_restart' ? null : Math.round(((done + 0.4) / Math.max(1, total)) * 100),
        detail:
          batch.status === 'waiting_hub_restart' ? '升级期间面板会短暂重连，重启后自动续跑。' : cur?.detail || '',
        actionKind: batch.cancelRequested ? null : 'hub_cancel_batch_update',
        actionTarget: batch.cancelRequested ? null : batch.batchId,
        testId: 'hub-batch-update-notification',
      });
    } else if (batch.status === 'cancelled') {
      this.notificationStore.upsert({
        id: `hub:batch-update:${batch.batchId}`,
        ownerPluginId: 'hub',
        ownerLabel: '插件中心',
        title: `批量更新已取消（成功 ${done}，已取消 ${cancelled}）`,
        status: 'succeeded',
        stage: '已取消剩余更新',
        progressMode: 'indeterminate',
        percent: null,
        detail: `已完成 ${done} 项，已取消 ${cancelled} 项。`,
        testId: 'hub-batch-update-notification',
      });
    } else {
      this.notificationStore.upsert({
        id: `hub:batch-update:${batch.batchId}`,
        ownerPluginId: 'hub',
        ownerLabel: '插件中心',
        title: `批量更新已完成（共 ${done} 项）`,
        status: 'succeeded',
        stage: '已完成',
        progressMode: 'indeterminate',
        percent: null,
        detail: `全部 ${done} 项组件已更新至目标版本。`,
        testId: 'hub-batch-update-notification',
      });
    }
  }

  private autoUpdateStatus() {
    const enabled = this.autoUpdateConfig.autoUpdateHub || this.autoUpdateConfig.autoUpdatePlugins;
    const nowSec = Math.floor(Date.now() / 1000);
    return {
      config: { ...this.autoUpdateConfig },
      idleProfile: {
        learning: false,
        sampleHours: 72,
        requiredSampleHours: 48,
        windowHours: [3, 4, 5],
        windowLabel: '03:00 - 06:00',
        currentlyIdle: true,
        idleReason: '',
      },
      lastCheckAt: nowSec - 3600 * 8,
      nextCheckAt: enabled ? nowSec + 3600 * 10 : null,
      summary: {
        text: enabled ? '已识别偏好空闲时段 03:00 - 06:00' : '自动更新未开启',
        lastOutcome: this.autoUpdateHistory[0] ?? null,
      },
      pausedTargets: [],
      history: this.autoUpdateHistory,
    };
  }

  private autoUpdatePayload() {
    return {
      ok: true,
      ...this.autoUpdateStatus(),
    };
  }

  handle(req: DemoRequestContext, getPackages: () => CatalogPackage[]): Response | null {
    const p = req.path;
    if (p === '/api/updates' && req.method === 'GET') {
      return jsonResponse(this.buildUpdatesSnapshot(getPackages()));
    }
    if (p === '/api/updates/check' && req.method === 'POST') {
      const body = req.bodyJson<{ scope?: string; target?: string; clearPermanentIgnore?: boolean }>();
      this.lastUpdateCheckAt = Math.floor(Date.now() / 1000);
      const packages = getPackages();
      if (body.target) {
        const key = String(body.target).trim();
        let rule = this.updateIgnores.get(key) ?? null;
        if (rule?.mode === 'all') {
          if (!body.clearPermanentIgnore) {
            return jsonResponse(
              {
                ok: false,
                errorCode: 'PERMANENT_IGNORE_ACTIVE',
                error: '当前已配置为永久忽略更新，需确认取消后再检查。',
              },
              409,
            );
          }
          this.updateIgnores.delete(key);
          rule = null;
        }
        if (key === 'hub') {
          const hasUpd = compareSemver(this.hubLatestVersion, this.hubVersion) > 0;
          let outcome;
          if (hasUpd && rule?.mode === 'version' && rule.version && compareSemver(this.hubLatestVersion, rule.version) <= 0) {
            outcome = {
              kind: 'ignored_version',
              targetKey: 'hub',
              targetName: 'Hub 本体',
              latestVersion: this.hubLatestVersion,
              ignoredVersion: rule.version,
              message: `最新版本为 ${this.hubLatestVersion}，已配置为忽略该版本`,
            };
          } else if (hasUpd) {
            outcome = {
              kind: 'update_available',
              targetKey: 'hub',
              targetName: 'Hub 本体',
              latestVersion: this.hubLatestVersion,
              ignoredVersion: null,
              message: `Hub 发现新版本 ${this.hubLatestVersion}`,
            };
          } else {
            outcome = {
              kind: 'up_to_date',
              targetKey: 'hub',
              targetName: 'Hub 本体',
              latestVersion: this.hubVersion,
              ignoredVersion: null,
              message: 'Hub 已是最新版本',
            };
          }
          return jsonResponse({ ...this.buildUpdatesSnapshot(packages), checkOutcome: outcome });
        }
        const pid = key.replace(/^plugin:/, '');
        const pkg = packages.find((x) => x.id === pid);
        if (!pkg || !pkg.managed || !pkg.installedVersion) {
          return errorResponse('未找到已安装的受管插件。', 404);
        }
        const hasUpd = compareSemver(pkg.version, pkg.installedVersion) > 0;
        let outcome;
        if (hasUpd && rule?.mode === 'version' && rule.version && compareSemver(pkg.version, rule.version) <= 0) {
          outcome = {
            kind: 'ignored_version',
            targetKey: key,
            targetName: pkg.name,
            latestVersion: pkg.version,
            ignoredVersion: rule.version,
            message: `最新版本为 ${pkg.version}，已配置为忽略该版本`,
          };
        } else if (hasUpd) {
          outcome = {
            kind: 'update_available',
            targetKey: key,
            targetName: pkg.name,
            latestVersion: pkg.version,
            ignoredVersion: null,
            message: `${pkg.name} 发现新版本 ${pkg.version}`,
          };
        } else {
          outcome = {
            kind: 'up_to_date',
            targetKey: key,
            targetName: pkg.name,
            latestVersion: pkg.version,
            ignoredVersion: null,
            message: `${pkg.name} 已是最新版本`,
          };
        }
        return jsonResponse({ ...this.buildUpdatesSnapshot(packages), checkOutcome: outcome });
      }
      return jsonResponse(this.buildUpdatesSnapshot(packages));
    }
    if (p === '/api/updates/ignore' && req.method === 'POST') {
      const body = req.bodyJson<{ target?: string; mode?: string; version?: string }>();
      const key = String(body.target || '').trim();
      const mode = String(body.mode || '');
      if (!key || !['none', 'version', 'all'].includes(mode)) {
        return errorResponse('忽略参数无效', 400);
      }
      if (mode === 'none') {
        this.updateIgnores.delete(key);
      } else if (mode === 'all') {
        this.updateIgnores.set(key, { mode: 'all', ignoredAt: Math.floor(Date.now() / 1000) });
      } else {
        this.updateIgnores.set(key, {
          mode: 'version',
          version: String(body.version || '').trim(),
          ignoredAt: Math.floor(Date.now() / 1000),
        });
      }
      return jsonResponse(this.buildUpdatesSnapshot(getPackages()));
    }
    if (p === '/api/updates/batch/start' && req.method === 'POST') {
      const body = req.bodyJson<{ targets?: string[] }>();
      const rawTargets = Array.isArray(body.targets) ? body.targets : [];
      if (rawTargets.length === 0) {
        return errorResponse('请至少选择一项要更新的组件。', 400);
      }
      if (this.batchUpdate && (this.batchUpdate.status === 'running' || this.batchUpdate.status === 'waiting_hub_restart')) {
        return errorResponse('已有批量更新任务正在进行中。', 409);
      }
      const packages = getPackages();
      const unique = Array.from(new Set(rawTargets.map((t) => String(t).trim())));
      const includesHub = unique.includes('hub');
      const items: BatchUpdateItem[] = [];
      if (includesHub) {
        items.push({
          targetKey: 'hub',
          targetType: 'hub',
          targetId: 'hub',
          name: 'Hub 本体',
          sourceId: 'official',
          sourceName: '内置第一方源',
          fromVersion: this.hubVersion,
          toVersion: this.hubLatestVersion,
          status: 'running',
          stage: '正在启动 Hub 更新服务',
          detail: '',
          percent: null,
          progressMode: 'indeterminate',
        });
      }
      for (const key of unique) {
        if (key === 'hub') continue;
        const pid = key.replace(/^plugin:/, '');
        const pkg = packages.find((x) => x.id === pid);
        if (!pkg || !pkg.installedVersion) continue;
        items.push({
          targetKey: key,
          targetType: 'plugin',
          targetId: pkg.id,
          name: pkg.name,
          sourceId: pkg.sourceId || 'official',
          sourceName: pkg.sourceName || '内置第一方源',
          fromVersion: pkg.installedVersion,
          toVersion: pkg.version,
          status: includesHub ? 'queued' : items.length === 0 ? 'running' : 'queued',
          stage: includesHub ? '排队中' : items.length === 0 ? '正在下载' : '排队中',
          detail: '',
          percent: includesHub ? null : items.length === 0 ? 45 : null,
          progressMode: includesHub ? 'indeterminate' : items.length === 0 ? 'determinate' : 'indeterminate',
        });
      }
      const nowSec = Math.floor(Date.now() / 1000);
      this.batchUpdate = {
        batchId: `demo-batch-${Date.now()}`,
        status: includesHub ? 'waiting_hub_restart' : 'running',
        createdAt: nowSec,
        updatedAt: nowSec,
        finishedAt: null,
        cancelRequested: false,
        currentTarget: items[0]?.targetKey ?? null,
        hubFromVersion: includesHub ? this.hubVersion : null,
        hubTargetVersion: includesHub ? this.hubLatestVersion : null,
        items,
      };
      this.pushBatchAggregateNotification();
      const createdBatchId = this.batchUpdate.batchId;
      const timer = setTimeout(() => {
        if (!this.batchUpdate || this.batchUpdate.batchId !== createdBatchId) return;
        if (this.batchUpdate.cancelRequested) return;
        const currentPackages = getPackages();
        for (const it of this.batchUpdate.items) {
          if (it.status === 'cancelled') continue;
          it.status = 'succeeded';
          it.stage = '已完成';
          it.percent = 100;
          it.progressMode = 'determinate';
          if (it.targetType === 'hub') {
            this.hubVersion = it.toVersion;
          } else {
            const targetPkg = currentPackages.find((x) => x.id === it.targetId);
            if (targetPkg) {
              targetPkg.installedVersion = targetPkg.version;
              targetPkg.status = 'installed';
              targetPkg.statusLabel = '已安装';
            }
          }
        }
        this.batchUpdate.status = 'completed';
        this.batchUpdate.currentTarget = null;
        this.batchUpdate.finishedAt = Math.floor(Date.now() / 1000);
        this.batchTimer = null;
        this.pushBatchAggregateNotification();
      }, 1000);
      if (typeof timer === 'object' && 'unref' in timer && typeof timer.unref === 'function') {
        timer.unref();
      }
      this.batchTimer = timer;
      return jsonResponse(this.buildUpdatesSnapshot(packages), 202);
    }
    if (p === '/api/updates/batch/cancel' && req.method === 'POST') {
      if (this.batchTimer !== null) {
        clearTimeout(this.batchTimer);
        this.batchTimer = null;
      }
      if (this.batchUpdate && (this.batchUpdate.status === 'running' || this.batchUpdate.status === 'waiting_hub_restart')) {
        this.batchUpdate.cancelRequested = true;
        for (const it of this.batchUpdate.items) {
          if (it.status === 'queued' || it.status === 'running') {
            it.status = 'cancelled';
            it.stage = '已取消';
            it.percent = null;
            it.progressMode = 'indeterminate';
          }
        }
        this.batchUpdate.status = 'cancelled';
        this.batchUpdate.currentTarget = null;
        this.batchUpdate.finishedAt = Math.floor(Date.now() / 1000);
        this.pushBatchAggregateNotification();
      }
      return jsonResponse(this.buildUpdatesSnapshot(getPackages()));
    }
    if (p === '/api/hub-update' && req.method === 'GET') {
      return jsonResponse({ ok: true, currentVersion: this.hubVersion, status: 'idle' });
    }
    if (p === '/api/hub-update/auto' && req.method === 'POST') {
      const body = req.bodyJson<{
        autoUpdateHub?: boolean;
        autoUpdatePlugins?: boolean;
        includeThirdPartySources?: boolean;
      }>();
      if (typeof body.autoUpdateHub === 'boolean') {
        this.autoUpdateConfig.autoUpdateHub = body.autoUpdateHub;
      }
      if (typeof body.autoUpdatePlugins === 'boolean') {
        this.autoUpdateConfig.autoUpdatePlugins = body.autoUpdatePlugins;
      }
      if (typeof body.includeThirdPartySources === 'boolean') {
        this.autoUpdateConfig.includeThirdPartySources = body.includeThirdPartySources;
      }
      return jsonResponse(this.autoUpdatePayload());
    }
    return null;
  }
}
