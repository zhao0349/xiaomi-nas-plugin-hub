import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import { upsertDemoNotification } from './notifications';
import {
  compareSemver,
  type DemoBatchUpdateItem,
  type DemoSourceItem,
  type HubStoreState,
} from './types';

export function autoUpdateStatus(state: HubStoreState) {
  const enabled = state.autoUpdateConfig.autoUpdateHub || state.autoUpdateConfig.autoUpdatePlugins;
  const nowSec = Math.floor(Date.now() / 1000);
  return {
    config: { ...state.autoUpdateConfig },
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
      lastOutcome: state.autoUpdateHistory[0] ?? null,
    },
    pausedTargets: [],
    history: state.autoUpdateHistory,
  };
}

export function autoUpdatePayload(state: HubStoreState) {
  return {
    ok: true,
    ...autoUpdateStatus(state),
  };
}

function buildUpdatesSnapshot(state: HubStoreState) {
  const hubHasUpdate = compareSemver(state.hubLatestVersion, state.hubVersion) > 0;
  const hubRule = state.updateIgnores.get('hub') ?? null;
  let hubEffectiveRule: { mode: 'version' | 'all'; version?: string; ignoredAt?: number } | null = null;
  let hubIgnored = false;
  if (hubRule) {
    if (hubRule.mode === 'all') {
      hubEffectiveRule = { ...hubRule };
      hubIgnored = true;
    } else if (hubRule.mode === 'version' && hubRule.version) {
      if (hubHasUpdate && compareSemver(state.hubLatestVersion, hubRule.version) <= 0) {
        hubEffectiveRule = { ...hubRule };
        hubIgnored = true;
      } else if (!hubHasUpdate && compareSemver(state.hubVersion, hubRule.version) < 0) {
        hubEffectiveRule = { ...hubRule };
      }
    }
  }

  const plugins = state.packages
    .filter((pkg) => pkg.managed && Boolean(pkg.installedVersion))
    .map((pkg) => {
      const installedVersion = String(pkg.installedVersion);
      const hasUpdate = compareSemver(pkg.version, installedVersion) > 0;
      const rule = state.updateIgnores.get(`plugin:${pkg.id}`) ?? null;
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
    lastCheckedAt: state.lastUpdateCheckAt,
    badgeCount,
    sourceError: null,
    hub: {
      targetKey: 'hub' as const,
      id: 'hub' as const,
      name: 'Hub 本体',
      currentVersion: state.hubVersion,
      latestVersion: hubHasUpdate ? state.hubLatestVersion : state.hubVersion,
      status: hubHasUpdate ? ('available' as const) : ('up_to_date' as const),
      message: '',
      error: null,
      checkedAt: state.lastUpdateCheckAt,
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
    batch: state.batchUpdate ? structuredClone(state.batchUpdate) : null,
    auto: autoUpdateStatus(state),
  };
}

function pushBatchAggregateNotification(state: HubStoreState): void {
  const batch = state.batchUpdate;
  if (!batch) return;
  const total = batch.items.length;
  const done = batch.items.filter((it) => it.status === 'succeeded').length;
  const cancelled = batch.items.filter((it) => it.status === 'cancelled').length;
  const active = batch.status === 'running' || batch.status === 'waiting_hub_restart';
  if (active) {
    const cur = batch.items.find((it) => it.status === 'running') ?? batch.items[0];
    upsertDemoNotification(state, {
      id: `hub:batch-update:${batch.batchId}`,
      ownerPluginId: 'hub',
      ownerLabel: '插件中心',
      title: `批量更新（${done + 1}/${total}）：${cur?.name || '更新中'}`,
      status: 'running',
      stage: cur?.stage || '正在更新',
      progressMode: batch.status === 'waiting_hub_restart' ? 'indeterminate' : 'determinate',
      percent:
        batch.status === 'waiting_hub_restart'
          ? null
          : Math.round(((done + 0.4) / Math.max(1, total)) * 100),
      detail:
        batch.status === 'waiting_hub_restart'
          ? '升级期间面板会短暂重连，重启后自动续跑。'
          : cur?.detail || '',
      actionKind: batch.cancelRequested ? null : 'hub_cancel_batch_update',
      actionTarget: batch.cancelRequested ? null : batch.batchId,
      testId: 'hub-batch-update-notification',
    });
  } else if (batch.status === 'cancelled') {
    upsertDemoNotification(state, {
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
    upsertDemoNotification(state, {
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

export function handleUpdatesAndSourcesRoutes(
  state: HubStoreState,
  req: DemoRequestContext,
): Response | null {
  const p = req.path;

  if (p === '/api/updates' && req.method === 'GET') {
    return jsonResponse(buildUpdatesSnapshot(state));
  }

  if (p === '/api/updates/check' && req.method === 'POST') {
    const body = req.bodyJson<{ scope?: string; target?: string; clearPermanentIgnore?: boolean }>();
    state.lastUpdateCheckAt = Math.floor(Date.now() / 1000);
    if (body.target) {
      const key = String(body.target).trim();
      let rule = state.updateIgnores.get(key) ?? null;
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
        state.updateIgnores.delete(key);
        rule = null;
      }
      if (key === 'hub') {
        const hasUpd = compareSemver(state.hubLatestVersion, state.hubVersion) > 0;
        let outcome;
        if (hasUpd && rule?.mode === 'version' && rule.version && compareSemver(state.hubLatestVersion, rule.version) <= 0) {
          outcome = {
            kind: 'ignored_version',
            targetKey: 'hub',
            targetName: 'Hub 本体',
            latestVersion: state.hubLatestVersion,
            ignoredVersion: rule.version,
            message: `最新版本为 ${state.hubLatestVersion}，已配置为忽略该版本`,
          };
        } else if (hasUpd) {
          outcome = {
            kind: 'update_available',
            targetKey: 'hub',
            targetName: 'Hub 本体',
            latestVersion: state.hubLatestVersion,
            ignoredVersion: null,
            message: `Hub 发现新版本 ${state.hubLatestVersion}`,
          };
        } else {
          outcome = {
            kind: 'up_to_date',
            targetKey: 'hub',
            targetName: 'Hub 本体',
            latestVersion: state.hubVersion,
            ignoredVersion: null,
            message: 'Hub 已是最新版本',
          };
        }
        return jsonResponse({ ...buildUpdatesSnapshot(state), checkOutcome: outcome });
      }
      const pid = key.replace(/^plugin:/, '');
      const pkg = state.packages.find((x) => x.id === pid);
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
      return jsonResponse({ ...buildUpdatesSnapshot(state), checkOutcome: outcome });
    }
    return jsonResponse(buildUpdatesSnapshot(state));
  }

  if (p === '/api/updates/ignore' && req.method === 'POST') {
    const body = req.bodyJson<{ target?: string; mode?: string; version?: string }>();
    const key = String(body.target || '').trim();
    const mode = String(body.mode || '');
    if (!key || !['none', 'version', 'all'].includes(mode)) {
      return errorResponse('忽略参数无效', 400);
    }
    if (mode === 'none') {
      state.updateIgnores.delete(key);
    } else if (mode === 'all') {
      state.updateIgnores.set(key, { mode: 'all', ignoredAt: Math.floor(Date.now() / 1000) });
    } else {
      state.updateIgnores.set(key, {
        mode: 'version',
        version: String(body.version || '').trim(),
        ignoredAt: Math.floor(Date.now() / 1000),
      });
    }
    return jsonResponse(buildUpdatesSnapshot(state));
  }

  if (p === '/api/updates/batch/start' && req.method === 'POST') {
    const body = req.bodyJson<{ targets?: string[] }>();
    const rawTargets = Array.isArray(body.targets) ? body.targets : [];
    if (rawTargets.length === 0) {
      return errorResponse('请至少选择一项要更新的组件。', 400);
    }
    if (state.batchUpdate && (state.batchUpdate.status === 'running' || state.batchUpdate.status === 'waiting_hub_restart')) {
      return errorResponse('已有批量更新任务正在进行中。', 409);
    }
    const unique = Array.from(new Set(rawTargets.map((t) => String(t).trim())));
    const includesHub = unique.includes('hub');
    const items: DemoBatchUpdateItem[] = [];
    if (includesHub) {
      items.push({
        targetKey: 'hub',
        targetType: 'hub',
        targetId: 'hub',
        name: 'Hub 本体',
        sourceId: 'official',
        sourceName: '内置第一方源',
        fromVersion: state.hubVersion,
        toVersion: state.hubLatestVersion,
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
      const pkg = state.packages.find((x) => x.id === pid);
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
    state.batchUpdate = {
      batchId: `demo-batch-${Date.now()}`,
      status: includesHub ? 'waiting_hub_restart' : 'running',
      createdAt: nowSec,
      updatedAt: nowSec,
      finishedAt: null,
      cancelRequested: false,
      currentTarget: items[0]?.targetKey ?? null,
      hubFromVersion: includesHub ? state.hubVersion : null,
      hubTargetVersion: includesHub ? state.hubLatestVersion : null,
      items,
    };
    pushBatchAggregateNotification(state);
    const createdBatchId = state.batchUpdate.batchId;
    const timer = setTimeout(() => {
      if (!state.batchUpdate || state.batchUpdate.batchId !== createdBatchId) return;
      if (state.batchUpdate.cancelRequested) return;
      for (const it of state.batchUpdate.items) {
        if (it.status === 'cancelled') continue;
        it.status = 'succeeded';
        it.stage = '已完成';
        it.percent = 100;
        it.progressMode = 'determinate';
        if (it.targetType === 'hub') {
          state.hubVersion = it.toVersion;
        } else {
          const targetPkg = state.packages.find((x) => x.id === it.targetId);
          if (targetPkg) {
            targetPkg.installedVersion = targetPkg.version;
            targetPkg.status = 'installed';
            targetPkg.statusLabel = '已安装';
          }
        }
      }
      state.batchUpdate.status = 'completed';
      state.batchUpdate.currentTarget = null;
      state.batchUpdate.finishedAt = Math.floor(Date.now() / 1000);
      state.batchTimer = null;
      pushBatchAggregateNotification(state);
    }, 1000);
    if (typeof timer === 'object' && 'unref' in timer && typeof timer.unref === 'function') {
      timer.unref();
    }
    state.batchTimer = timer;
    return jsonResponse(buildUpdatesSnapshot(state), 202);
  }

  if (p === '/api/updates/batch/cancel' && req.method === 'POST') {
    if (state.batchTimer !== null) {
      clearTimeout(state.batchTimer);
      state.batchTimer = null;
    }
    if (state.batchUpdate && (state.batchUpdate.status === 'running' || state.batchUpdate.status === 'waiting_hub_restart')) {
      state.batchUpdate.cancelRequested = true;
      for (const it of state.batchUpdate.items) {
        if (it.status === 'queued' || it.status === 'running') {
          it.status = 'cancelled';
          it.stage = '已取消';
          it.percent = null;
          it.progressMode = 'indeterminate';
        }
      }
      state.batchUpdate.status = 'cancelled';
      state.batchUpdate.currentTarget = null;
      state.batchUpdate.finishedAt = Math.floor(Date.now() / 1000);
      pushBatchAggregateNotification(state);
    }
    return jsonResponse(buildUpdatesSnapshot(state));
  }

  if (p === '/api/hub-update' && req.method === 'GET') {
    return jsonResponse({ ok: true, currentVersion: state.hubVersion, status: 'idle' });
  }

  if (p === '/api/hub-update/auto' && req.method === 'POST') {
    const body = req.bodyJson<{
      autoUpdateHub?: boolean;
      autoUpdatePlugins?: boolean;
      includeThirdPartySources?: boolean;
    }>();
    if (typeof body.autoUpdateHub === 'boolean') {
      state.autoUpdateConfig.autoUpdateHub = body.autoUpdateHub;
    }
    if (typeof body.autoUpdatePlugins === 'boolean') {
      state.autoUpdateConfig.autoUpdatePlugins = body.autoUpdatePlugins;
    }
    if (typeof body.includeThirdPartySources === 'boolean') {
      state.autoUpdateConfig.includeThirdPartySources = body.includeThirdPartySources;
    }
    return jsonResponse(autoUpdatePayload(state));
  }

  if (p === '/api/sources' && req.method === 'GET') {
    return jsonResponse({ ok: true, sources: state.sources });
  }

  if (p === '/api/sources/preview' && req.method === 'POST') {
    const body = req.bodyJson<{ url?: string }>();
    const url = String(body.url || '').trim();
    const candidate: DemoSourceItem = {
      id: `src-${Date.now()}`,
      name: '第三方签名社区源 (Demo)',
      url,
      fingerprint: 'SHA256:4a91f0c8e7b2d1650f3a9e8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e2f1a0b9c8d',
      enabled: true,
    };
    state.pendingPreviewCandidate = candidate;
    return jsonResponse({ ok: true, source: candidate });
  }

  if (p === '/api/sources/add' && req.method === 'POST') {
    const body = req.bodyJson<{ url?: string; fingerprint?: string }>();
    const item = state.pendingPreviewCandidate ?? {
      id: `src-${Date.now()}`,
      name: '第三方软件源',
      url: String(body.url || 'https://example.com/catalog.json'),
      fingerprint: String(body.fingerprint || 'SHA256:demo'),
      enabled: true,
    };
    if (!state.sources.some((s) => s.url === item.url)) {
      state.sources.push(item);
    }
    state.pendingPreviewCandidate = null;
    return jsonResponse({ ok: true, sources: state.sources });
  }

  if ((p === '/api/sources/enable' || p === '/api/sources/disable') && req.method === 'POST') {
    const body = req.bodyJson<{ id?: string }>();
    const enabled = p.endsWith('/enable');
    state.sources = state.sources.map((s) => (s.id === body.id ? { ...s, enabled } : s));
    return jsonResponse({ ok: true, sources: state.sources });
  }

  if (p === '/api/sources/remove' && req.method === 'POST') {
    const body = req.bodyJson<{ id?: string }>();
    state.sources = state.sources.filter((s) => s.id !== body.id || s.id === 'official');
    return jsonResponse({ ok: true, sources: state.sources });
  }

  if (p === '/api/sources/refresh' && req.method === 'POST') {
    return jsonResponse({ ok: true, sources: state.sources });
  }

  return null;
}
