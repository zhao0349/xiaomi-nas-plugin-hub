import { diagnosticZip } from '../diagnosticZip';
import {
  buildDiagnosticsDownloadEndpoint,
  buildScopedDiagnosticsEndpoint,
  DEFAULT_VIEW_FILTERS,
  type DiagnosticsQuery,
  type DiagnosticsScope,
  type LogSettings,
} from '../../../../frontend/src/lib/diagnosticsClient';
import type { DeveloperModeStatus } from '../../../../frontend/src/lib/developerModeState';
import type { CatalogPackage, OfficialAppItem } from '../../../../frontend/src/lib/pluginCardState';
import type { WebAppCardItem } from '../../../../frontend/src/lib/webApps';
import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import { FIRST_PARTY_BRIDGE_IDS, OFFICIAL_SIGNER, type DemoSourceItem } from './fixtures';
import type { AutoUpdateConfig, AutoUpdateHistoryItem } from './updates';

export interface DiagnosticsDependencies {
  packages: readonly CatalogPackage[];
  officialApps: readonly OfficialAppItem[];
  hubVersion: string;
  webApps: readonly WebAppCardItem[];
  liveDeveloperMode: () => DeveloperModeStatus;
  autoUpdateConfig: AutoUpdateConfig;
  autoUpdateHistory: readonly AutoUpdateHistoryItem[];
  sources: readonly DemoSourceItem[];
}

export class DemoDiagnosticsStore {
  private logSettings: LogSettings = { level: 'INFO', maxFileMiB: 1 };

  reset(): void {
    this.logSettings = { level: 'INFO', maxFileMiB: 1 };
  }

  private buildDiagnosticsReport(
    deps: DiagnosticsDependencies,
    includeLogs: boolean,
    windowMinutes: number,
    fullLogs: boolean,
    pluginId?: string,
  ) {
    const mkSvc = (unit: string, activeState = 'active', subState = 'running') => ({
      unit,
      loadState: 'loaded',
      activeState,
      subState,
      result: 'success',
      execMainStatus: 0,
      nRestarts: 0,
      memoryCurrentBytes: 24 * 1024 * 1024,
    });
    if (pluginId !== undefined) {
      const pkg = deps.packages.find((x) => x.id === pluginId && x.managed && x.installedVersion);
      if (!pkg) return null;
      const unit = `xmhub-${pkg.id}.service`;
      const generatedAt = new Date().toISOString();
      return {
        schemaVersion: 2,
        generatedAt,
        scope: { pluginId },
        reviewNotice: '本插件的合成诊断示例。',
        options: { includeLogs, windowMinutes, fullLogs, maxBytes: (fullLogs ? 16384 : 512) * 1024 },
        truncated: false,
        truncationReasons: [],
        sectionStatus: { plugins: 'ok', logs: includeLogs ? 'ok' : 'skipped' },
        hub: { version: deps.hubVersion },
        plugins: {
          packages: [
            {
              id: pkg.id,
              installedVersion: pkg.installedVersion,
              managed: true,
              status: 'installed',
              service: unit,
              serviceStatus: mkSvc(unit),
            },
          ],
        },
        logs: {
          enabled: includeLogs,
          windowMinutes,
          unitsQueried: includeLogs ? [unit] : [],
          entries: includeLogs
            ? [{ timestamp: generatedAt, unit, priority: '6', message: 'event=service_started' }]
            : [],
          persistentEntries: [],
          omittedUnits: [],
          droppedUnsafeCount: 0,
        },
      };
    }
    const installedPkgs = deps.packages.filter((x) => x.managed && x.status !== 'not_installed');
    return {
      schemaVersion: 2,
      generatedAt: new Date().toISOString(),
      reviewNotice: '浏览器离线/在线交互演示生成的脱敏诊断快照，不包含任何真实设备凭据或 /nas/pool0 用户文件路径。',
      options: {
        includeLogs,
        windowMinutes,
        fullLogs,
        maxBytes: fullLogs ? 16 * 1024 * 1024 : 512 * 1024,
      },
      truncated: false,
      truncationReasons: [],
      sectionStatus: {
        host: 'ok',
        preflight: 'ok',
        hub: 'ok',
        plugins: 'ok',
        logs: includeLogs ? 'ok' : 'skipped',
      },
      host: {
        architecture: 'aarch64',
        kernel: '6.6.35-yocto-standard',
        pythonVersion: '3.12.4',
        isolatedRoot: false,
        uptimeSec: 186420,
        loadAvg: { '1m': 0.34, '5m': 0.28, '15m': 0.25 },
        memory: { totalBytes: 3911 * 1024 * 1024, availableBytes: 1820 * 1024 * 1024 },
        dataDisk: { totalBytes: 4294967296, freeBytes: 2415919104 },
        tmpDisk: { totalBytes: 1955 * 1024 * 1024, freeBytes: 1890 * 1024 * 1024 },
        runDisk: { totalBytes: 1955 * 1024 * 1024, freeBytes: 1930 * 1024 * 1024 },
        pool0Mounted: true,
        pool0FsType: 'fuse.cfs',
      },
      preflight: {
        ok: true,
        summary: { pass: 9, warn: 0, fail: 0, info: 0 },
        checks: [
          { id: 'root_privilege', status: 'pass', summary: 'Running as root (uid=0)' },
          { id: 'trust_anchor', status: 'pass', summary: 'Pinned trust anchor verified' },
        ],
      },
      hub: {
        version: deps.hubVersion,
        trustAnchor: {
          present: true,
          valid: true,
          sha256: OFFICIAL_SIGNER.replace(/^SHA256:/, ''),
          error: null,
        },
        nativeProjectionsStatus: 'ok',
        nativeProjectionKeys: [
          ...deps.packages
            .filter((x) => x.managed && Boolean(x.installedVersion) && Boolean(x.nativeProjected) && x.nativeProjectionKey)
            .map((x) => String(x.nativeProjectionKey)),
          ...deps.webApps.filter((w) => w.pinned).map((w) => w.key),
        ],
        filesPresence: {
          nativeEntryJson: true,
          nativeProjectionsJson: true,
          nativeAccessJson: true,
          webAppsJson: true,
        },
        webApps: {
          count: deps.webApps.length,
          pinnedCount: deps.webApps.filter((w) => w.pinned).length,
          proxyCount: deps.webApps.filter((w) => w.openMode !== 'redirect').length,
          redirectCount: deps.webApps.filter((w) => w.openMode === 'redirect').length,
          proxyRunning: true,
        },
        developerMode: (() => {
          const liveDev = deps.liveDeveloperMode();
          return {
            state: liveDev.state,
            enabled: liveDev.enabled,
            enabledAtMs: liveDev.enabledAtMs,
            expiresAtMs: liveDev.expiresAtMs,
          };
        })(),
        update: { status: 'idle', latestVersion: null, message: null },
        autoUpdate: {
          ...deps.autoUpdateConfig,
          learning: false,
          sampleHours: 72,
          lastCheckAt: Math.floor(Date.now() / 1000) - 3600,
          nextCheckAt: Math.floor(Date.now() / 1000) + 39600,
          pausedCount: 0,
          pausedTargets: [],
          historyCount: deps.autoUpdateHistory.length,
          recentHistory: deps.autoUpdateHistory.slice(0, 5),
        },
        marketSources: deps.sources.map((s) => ({
          id: s.id,
          name: s.name,
          url: s.url,
          fingerprint: s.fingerprint,
          enabled: s.enabled,
          cachePresent: true,
          cacheVerified: true,
          cachedGeneratedAt: Math.floor(Date.now() / 1000) - 1800,
          cachedPackageCount: deps.packages.length,
        })),
        recentOperations: [
          {
            operationId: 'demo-op-1',
            kind: 'plugin_install',
            target: 'songloft',
            operationStatus: 'succeeded',
            stage: 'completed',
            errorCode: null,
            error: null,
            errorStatus: null,
            startedAtMs: Date.now() - 86400_000,
            updatedAtMs: Date.now() - 86390_000,
            finishedAtMs: Date.now() - 86390_000,
          },
        ],
        unixSocket: {
          path: '/run/xiaomi-plugin-hub/http.sock',
          present: true,
          mode: '0660',
          group: 'www-data',
          proxyUser: 'www-data',
          proxyAccessible: true,
        },
        healthz: {
          status: 'ok',
          reachable: true,
          httpStatus: 200,
          latencyMs: 2,
          deferUpdate: false,
          deferReason: null,
          error: null,
        },
        services: {
          hub: mkSvc('xiaomi-plugin-hub.service'),
          restore: mkSvc('xiaomi-plugin-hub-restore.service', 'active', 'exited'),
          update: mkSvc('xiaomi-plugin-hub-update.service', 'inactive', 'dead'),
        },
        dependencyServices: {
          nginx: mkSvc('nginx.service'),
          docker: mkSvc('docker.service'),
          crond: mkSvc('crond.service'),
        },
      },
      plugins: {
        catalogAvailable: true,
        officialAppCount: deps.officialApps.length,
        installedCount: installedPkgs.length,
        unhealthyCount: 0,
        packages: deps.packages.map((pkg) => {
          const isBridge = FIRST_PARTY_BRIDGE_IDS.has(pkg.id);
          const isManagedInstalled = pkg.managed && Boolean(pkg.installedVersion);
          return {
            id: pkg.id,
            name: pkg.name,
            status: pkg.status === 'external' ? 'external' : isManagedInstalled ? 'installed' : 'not_installed',
            managed: isManagedInstalled,
            catalogVersion: pkg.version,
            installedVersion: pkg.installedVersion,
            sourceId: pkg.sourceId ?? 'official',
            sourceName: pkg.sourceName ?? '内置第一方源',
            signatureStatus: isManagedInstalled ? pkg.signatureStatus ?? 'official' : null,
            signerFingerprint: null,
            installedAt: pkg.installedAt ? Math.floor(pkg.installedAt / 1000) : null,
            nativeProjected: Boolean(pkg.nativeProjected),
            nativeProjectionKey: pkg.nativeProjectionKey ?? null,
            service: isManagedInstalled ? `xmhub-${pkg.id}.service` : null,
            serviceStatus: isManagedInstalled ? mkSvc(`xmhub-${pkg.id}.service`) : null,
            unixSocket: isManagedInstalled
              ? {
                  path: `/run/xmhub-${pkg.id}/http.sock`,
                  present: true,
                  mode: isBridge ? '0660' : '0600',
                  group: isBridge ? 'www-data' : 'root',
                  proxyUser: isBridge ? 'www-data' : 'root',
                  proxyAccessible: true,
                }
              : null,
            healthz: isManagedInstalled
              ? {
                  status: 'ok',
                  reachable: true,
                  httpStatus: 200,
                  latencyMs: 3,
                  deferUpdate: false,
                  deferReason: null,
                  error: null,
                }
              : null,
          };
        }),
      },
      logs: {
        enabled: includeLogs,
        windowMinutes,
        unitsQueried: includeLogs
          ? ['xiaomi-plugin-hub.service', 'xiaomi-plugin-hub-restore.service', 'syslog:xiaomi-plugin-hub-restore']
          : [],
        entries: includeLogs
          ? [
              {
                timestamp: new Date().toISOString(),
                unit: 'xiaomi-plugin-hub.service',
                priority: '6',
                message: 'Hub catalog reconciled in demo runtime.',
              },
            ]
          : [],
        persistentFilesRead: includeLogs ? ['hub.log'] : [],
        persistentEntries: includeLogs
          ? [
              {
                timestamp: new Date().toISOString(),
                service: 'hub',
                level: 'INFO',
                priority: '6',
                file: 'hub.log',
                message: 'event=service_started',
              },
            ]
          : [],
        persistentOmittedFiles: [],
        droppedUnsafeCount: 0,
        omittedUnits: [],
      },
    };
  }

  handle(req: DemoRequestContext, deps: DiagnosticsDependencies): Response | null {
    const p = req.path;
    if (p === '/api/log-settings' && ['GET', 'POST'].includes(req.method)) {
      if (req.method === 'POST') {
        const settings = req.bodyJson<LogSettings>();
        if (
          !['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'].includes(settings.level) ||
          !Number.isInteger(settings.maxFileMiB) ||
          settings.maxFileMiB < 1 ||
          settings.maxFileMiB > 8
        ) {
          return errorResponse('日志设置无效', 400, { errorCode: 'INVALID_REQUEST' });
        }
        this.logSettings = settings;
      }
      return jsonResponse({
        ok: true,
        settings: this.logSettings,
        defaults: { level: 'INFO', maxFileMiB: 1 },
        limits: { minFileMiB: 1, maxFileMiB: 8 },
      });
    }
    const prepareDiag = p === '/api/diagnostics/prepare-download' && req.method === 'POST';
    if (prepareDiag || (req.method === 'GET' && (p === '/api/diagnostics' || p === '/api/diagnostics/download'))) {
      const body = prepareDiag
        ? req.bodyJson<{ pluginId?: string; includeLogs?: boolean; windowMinutes?: number }>()
        : undefined;
      const scoped = prepareDiag ? req.bodyJson<Partial<DiagnosticsQuery>>() : null;
      const scope = scoped?.scope ?? req.searchParams.get('scope');
      if (scope !== null) {
        if (!['overview', 'all', 'plugins'].includes(scope)) {
          return errorResponse('范围无效', 400, { errorCode: 'INVALID_REQUEST' });
        }
        const pluginIds =
          scope === 'plugins'
            ? (scoped?.pluginIds ?? (req.searchParams.get('pluginIds') || '').split(',').filter(Boolean))
            : [];
        if (
          !Array.isArray(pluginIds) ||
          (scope === 'plugins' && !pluginIds.length) ||
          pluginIds.some((id) => typeof id !== 'string' || !/^[a-z0-9][a-z0-9-]{2,39}$/.test(id))
        ) {
          return errorResponse('插件范围无效', 400, { errorCode: 'INVALID_REQUEST' });
        }
        const active = deps.packages.filter((pkg) => pkg.managed && pkg.installedVersion);
        if (pluginIds.some((id) => !active.some((pkg) => pkg.id === id))) {
          return errorResponse('找不到受管插件', 404, { errorCode: 'PLUGIN_NOT_FOUND' });
        }
        const selected = scope === 'plugins' ? active.filter((pkg) => pluginIds.includes(pkg.id)) : active;
        const preview = p === '/api/diagnostics';
        const windowMinutes = Number(scoped?.windowMinutes ?? req.searchParams.get('windowMinutes') ?? 60);
        if (!Number.isInteger(windowMinutes) || (windowMinutes !== 0 && (windowMinutes < 5 || windowMinutes > 1440))) {
          return errorResponse('时间窗无效', 400);
        }
        const includeLogs = scope !== 'overview';
        const full = this.buildDiagnosticsReport(deps, false, windowMinutes, !preview)!;
        const generatedAt = full.generatedAt;
        const sources = includeLogs
          ? [
              ...(scope === 'all' ? [{ id: 'hub', label: 'Hub' }] : []),
              ...selected.map((pkg) => ({ id: pkg.id, label: pkg.name })),
            ]
          : [];
        const logs = sources.flatMap((source) =>
          Array.from({ length: 32 }, (_, i) => ({
            source: source.id,
            timestamp: new Date(Date.parse(generatedAt) - i * 1000).toISOString(),
            level: i % 5 === 0 ? 'warning' : 'info',
            priority: i % 5 === 0 ? '4' : '6',
            message: i % 5 === 0 ? 'event=retry_scheduled' : 'event=service_started',
            truncated: false,
          })),
        );
        logs.sort((a, b) => b.timestamp.localeCompare(a.timestamp) || b.source.localeCompare(a.source));
        const filters = req.searchParams;
        const filtered = preview
          ? logs.filter(
              (log) =>
                (!filters.has('source') || filters.get('source') === log.source) &&
                (!filters.has('level') || filters.get('level') === 'all' || filters.get('level') === log.level.toLowerCase()) &&
                (!filters.has('keyword') || log.message.toLowerCase().includes(filters.get('keyword')!.toLowerCase())) &&
                (!filters.has('from') || Date.parse(log.timestamp) >= Date.parse(filters.get('from')!)) &&
                (!filters.has('to') || Date.parse(log.timestamp) <= Date.parse(filters.get('to')!)),
            )
          : [...logs].reverse();
        const cursor = Number(filters.get('cursor') || '0');
        if (!Number.isInteger(cursor) || cursor < 0) return errorResponse('分页范围无效', 400);
        const page = Math.floor(cursor / 200) + 1;
        const nextCursor = cursor + 200 < filtered.length ? String(cursor + 200) : null;
        const report = {
          ...(scope === 'plugins'
            ? {
                hub: { version: deps.hubVersion },
                plugins: {
                  packages: selected.map((pkg) => ({
                    id: pkg.id,
                    name: pkg.name,
                    installedVersion: pkg.installedVersion,
                    managed: true,
                    service: `xmhub-${pkg.id}.service`,
                    status: 'installed',
                    serviceStatus: { activeState: 'active', allowed: true },
                  })),
                },
                schemaVersion: 2,
                generatedAt,
                reviewNotice: '本插件范围的合成诊断示例。',
              }
            : full),
          schemaVersion: 3,
          scope: { kind: scope, pluginIds },
          options: { includeLogs, windowMinutes, maxBytes: 256 * 1024, maxRawBytes: 64 * 1024 * 1024 },
          truncated: false,
          truncationReasons: [],
          sectionStatus: { plugins: 'ok', logs: includeLogs ? 'ok' : 'skipped' },
          logs: {
            enabled: includeLogs,
            entries: preview ? filtered.slice(cursor, cursor + 200) : filtered,
            sources,
            droppedUnsafeCount: 0,
            omittedUnits: [],
            persistentOmittedFiles: [],
            truncatedRecordCount: 0,
            unknownTimestampCount: 0,
          },
          ...(preview
            ? { pagination: { page, pageSize: 200, totalEntries: filtered.length, hasMore: nextCursor !== null, nextCursor } }
            : {}),
        };
        const filename = `xiaomi-nas-plugin-hub-demo-diagnostics-${scope}.zip`;
        if (preview) {
          return jsonResponse({
            ok: true,
            filename,
            diagnostics: report,
            downloadBridge: {
              androidNormalDownload: false,
              windowsMicroApp: false,
              browserHttp: true,
            },
          });
        }
        const zip = diagnosticZip({
          'diagnostics.json': JSON.stringify(report, null, 2) + '\n',
          'diagnostics.txt':
            `Generated: ${generatedAt} | Scope: ${scope} | ${pluginIds.join(',')}\n` +
            filtered.map((log) => `${log.timestamp} [${log.level}] [${log.source}] ${log.message}`).join('\n') +
            '\n',
        });
        if (prepareDiag) {
          return jsonResponse({
            ok: true,
            fileServicePath: `/pool0/data/PluginHub-Exports/diagnostics/${filename}`,
            filename,
            size: zip.byteLength,
            mtime: Math.floor(Date.now() / 1000),
            mimeType: 'application/zip',
            browserDownloadUrl: buildScopedDiagnosticsEndpoint(
              { ...DEFAULT_VIEW_FILTERS, scope: scope as DiagnosticsScope, pluginIds, windowMinutes },
              true,
            ),
          });
        }
        return new Response(zip, {
          status: 200,
          headers: {
            'Content-Type': 'application/zip',
            'Content-Disposition': `attachment; filename="${filename}"`,
          },
        });
      }
      const pluginId = body ? body.pluginId : (req.searchParams.get('pluginId') ?? undefined);
      if (pluginId !== undefined && (typeof pluginId !== 'string' || !/^[a-z0-9][a-z0-9-]{2,39}$/.test(pluginId))) {
        return errorResponse('插件 ID 无效', 400, { errorCode: 'INVALID_REQUEST' });
      }
      const includeLogs = body ? body.includeLogs === true : req.searchParams.get('includeLogs') === '1';
      const rawWin = Number(body?.windowMinutes ?? req.searchParams.get('windowMinutes') ?? 60);
      const windowMinutes = Number.isFinite(rawWin) ? Math.max(5, Math.min(180, Math.round(rawWin))) : 60;
      const report = this.buildDiagnosticsReport(deps, includeLogs, windowMinutes, p !== '/api/diagnostics', pluginId);
      if (!report) return errorResponse('找不到已安装的受管插件', 404, { errorCode: 'PLUGIN_NOT_FOUND' });
      const filename = `xiaomi-nas-plugin-hub-demo-diagnostics${pluginId ? '-' + pluginId : ''}.json`;
      if (p === '/api/diagnostics') {
        return jsonResponse({
          ok: true,
          filename,
          diagnostics: report,
          downloadBridge: {
            androidNormalDownload: false,
            windowsMicroApp: false,
            browserHttp: true,
          },
        });
      }
      const text = `${JSON.stringify(report, null, 2)}\n`;
      if (prepareDiag) {
        return jsonResponse({
          ok: true,
          fileServicePath: `/pool0/data/PluginHub-Exports/diagnostics/${filename}`,
          filename,
          size: new TextEncoder().encode(text).length,
          mtime: Math.floor(Date.now() / 1000),
          mimeType: 'application/json',
          browserDownloadUrl: buildDiagnosticsDownloadEndpoint(includeLogs, windowMinutes, pluginId),
        });
      }
      return new Response(text, {
        status: 200,
        headers: {
          'Content-Type': 'application/json; charset=utf-8',
          'Content-Disposition': `attachment; filename="${filename}"`,
        },
      });
    }
    return null;
  }
}
