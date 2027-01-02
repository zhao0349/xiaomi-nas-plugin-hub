import type {
  DockerWebCandidate,
  WebAppCardItem,
  WebAppContainerRef,
  WebAppOpenMode,
  WebAppScheme,
} from '../../../../frontend/src/lib/webApps';
import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import { DEMO_WEB_APP_PRESETS } from './fixtures';
import { DEMO_SAMPLE_FAVICON_PNG_B64, type HubStoreState } from './types';

export function handleWebAppRoutes(state: HubStoreState, req: DemoRequestContext): Response | null {
  const p = req.path;

  if (p === '/api/web-apps' && req.method === 'GET') {
    return jsonResponse({
      ok: true,
      apps: state.webApps,
      reservedPorts: state.webAppReservedPorts,
    });
  }

  if (p === '/api/web-apps/docker-candidates' && req.method === 'GET') {
    const byPort = new Map<number, string>();
    for (const app of state.webApps) {
      byPort.set(app.target.port, app.key);
    }
    const candidates: DockerWebCandidate[] = [
      {
        containerId: 'demo-portainer-1',
        name: '/portainer',
        image: 'portainer/portainer-ce:2.21.0',
        state: 'running',
        status: 'Up 5 days',
        networkMode: 'bridge',
        composeProject: 'infra',
        composeService: 'portainer',
        ports: [9443, 9000],
        suggestedPort: 9443,
        suggestedScheme: 'https',
        suggestedEntryPath: '/',
        suggestedOpenMode: 'proxy_direct',
        suggestedTlsInsecure: true,
        suggestedSendForwardedPrefix: false,
        presetId: 'portainer',
        presetLabel: 'Portainer',
        presetNote: DEMO_WEB_APP_PRESETS.find((preset) => preset.id === 'portainer')?.note ?? '',
        alreadyLinkedKey: byPort.get(9443) ?? null,
      },
      {
        containerId: 'demo-homebridge-1',
        name: '/homebridge',
        image: 'homebridge/homebridge:latest',
        state: 'running',
        status: 'Up 3 days',
        networkMode: 'host',
        composeProject: 'smarthome',
        composeService: 'homebridge',
        ports: [8581],
        suggestedPort: 8581,
        suggestedScheme: 'http',
        suggestedEntryPath: '/',
        suggestedOpenMode: 'proxy_rewrite_base',
        suggestedTlsInsecure: false,
        suggestedSendForwardedPrefix: true,
        presetId: 'homebridge',
        presetLabel: 'Homebridge',
        presetNote: DEMO_WEB_APP_PRESETS.find((preset) => preset.id === 'homebridge')?.note ?? '',
        alreadyLinkedKey: byPort.get(8581) ?? null,
      },
    ];
    return jsonResponse({
      ok: true,
      available: true,
      reason: null,
      candidates,
      presets: DEMO_WEB_APP_PRESETS,
      reservedPorts: state.webAppReservedPorts,
    });
  }

  if (p === '/api/web-apps/probe' && req.method === 'POST') {
    const body = req.bodyJson<{ scheme?: WebAppScheme; port?: number; entryPath?: string }>();
    const port = Number(body.port || 0);
    if (state.webAppReservedPorts.includes(port)) {
      return errorResponse(`端口 ${port} 已被系统或托管插件保留占用`, 409);
    }
    const entryPath = String(body.entryPath || '/');
    const recommendedMode: WebAppOpenMode =
      port === 8581 ? 'proxy_rewrite_base' : port === 8123 ? 'redirect' : 'proxy_direct';
    return jsonResponse({
      ok: true,
      probe: {
        reachable: true,
        statusCode: 200,
        finalPath: entryPath,
        latencyMs: 9,
        contentType: 'text/html',
        truncated: false,
        redirectBlocked: false,
        title: port === 8581 ? 'Homebridge UI' : '演示 Web 应用',
        baseHref: port === 8581 ? '/' : null,
        heuristicSignals: port === 8581 ? ['base_href:/'] : [],
        recommendedMode,
        reason:
          recommendedMode === 'proxy_rewrite_base'
            ? '检测到 <base href="/">，建议启用「重写 HTML <base>」。'
            : '回环服务响应正常且未发现根路径强依赖，建议标准反代。',
        favicon: {
          mimeType: 'image/png',
          dataBase64: DEMO_SAMPLE_FAVICON_PNG_B64,
        },
      },
    });
  }

  if (p === '/api/web-apps/create' && req.method === 'POST') {
    const body = req.bodyJson<{
      name?: string;
      summary?: string;
      target?: { scheme?: WebAppScheme; port?: number; entryPath?: string; tlsInsecure?: boolean };
      openMode?: WebAppOpenMode;
      sendForwardedPrefix?: boolean;
      autoRedirectOnLan?: boolean;
      pinned?: boolean;
      container?: WebAppContainerRef | null;
      iconPngBase64?: string;
    }>();
    const port = Number(body.target?.port || 0);
    const scheme: WebAppScheme = body.target?.scheme === 'https' ? 'https' : 'http';
    const entryPath = String(body.target?.entryPath || '/');
    if (state.webAppReservedPorts.includes(port)) {
      return errorResponse(`端口 ${port} 已被保留占用`, 409);
    }
    if (
      state.webApps.some(
        (a) => a.target.scheme === scheme && a.target.port === port && a.target.entryPath === entryPath,
      )
    ) {
      return errorResponse(`已存在指向 ${scheme}://127.0.0.1:${port}${entryPath} 的卡片`, 409);
    }
    const id = state.nextWebAppId++;
    const key = `xmhubweb${id}`;
    if (typeof body.iconPngBase64 === 'string' && body.iconPngBase64.trim()) {
      state.webAppIcons.set(key, body.iconPngBase64.trim());
    } else {
      state.webAppIcons.delete(key);
    }
    const openMode: WebAppOpenMode =
      body.openMode === 'proxy_rewrite_base' || body.openMode === 'redirect'
        ? body.openMode
        : 'proxy_direct';
    const pinned = body.pinned !== false;
    const nowSec = Math.floor(Date.now() / 1000);
    const card: WebAppCardItem = {
      id,
      key,
      name: String(body.name || 'Web 应用').trim(),
      summary: String(body.summary || '').trim(),
      target: {
        host: '127.0.0.1',
        scheme,
        port,
        entryPath,
        tlsInsecure: scheme === 'https' ? Boolean(body.target?.tlsInsecure) : false,
      },
      openMode,
      sendForwardedPrefix: Boolean(body.sendForwardedPrefix),
      autoRedirectOnLan: body.autoRedirectOnLan !== false,
      container: body.container ?? null,
      iconVersion: 1,
      pinned,
      iconUrl: `catalog/webapp-icons/${key}.png?v=1`,
      nativeProjectionUrl: pinned ? `/plugin/10001/${key}/index.html#/` : null,
      lanProxyPreviewUrl: openMode !== 'redirect' ? `web-apps/${key}/app${entryPath}` : null,
      createdAt: nowSec,
      updatedAt: nowSec,
    };
    state.webApps = [...state.webApps, card];
    return jsonResponse({ ok: true, app: card, apps: state.webApps });
  }

  if (p === '/api/web-apps/update' && req.method === 'POST') {
    const body = req.bodyJson<{
      key?: string;
      name?: string;
      summary?: string;
      target?: { scheme?: WebAppScheme; port?: number; entryPath?: string; tlsInsecure?: boolean };
      openMode?: WebAppOpenMode;
      sendForwardedPrefix?: boolean;
      autoRedirectOnLan?: boolean;
      pinned?: boolean;
      iconPngBase64?: string;
      resetIcon?: boolean;
    }>();
    const idx = state.webApps.findIndex((a) => a.key === body.key);
    if (idx < 0) return errorResponse('未找到目标 Web 应用卡片', 404);
    const prev = state.webApps[idx];
    const scheme: WebAppScheme = body.target?.scheme ?? prev.target.scheme;
    const port = Number(body.target?.port ?? prev.target.port);
    const entryPath = String(body.target?.entryPath ?? prev.target.entryPath);
    const openMode: WebAppOpenMode = body.openMode ?? prev.openMode;
    const pinned = body.pinned !== undefined ? Boolean(body.pinned) : prev.pinned;
    const iconVer = prev.iconVersion + (body.iconPngBase64 || body.resetIcon ? 1 : 0);
    if (typeof body.iconPngBase64 === 'string' && body.iconPngBase64.trim()) {
      state.webAppIcons.set(prev.key, body.iconPngBase64.trim());
    } else if (body.resetIcon) {
      state.webAppIcons.delete(prev.key);
    }
    const next: WebAppCardItem = {
      ...prev,
      name: body.name !== undefined ? String(body.name).trim() : prev.name,
      summary: body.summary !== undefined ? String(body.summary).trim() : prev.summary,
      target: {
        host: '127.0.0.1',
        scheme,
        port,
        entryPath,
        tlsInsecure: scheme === 'https' ? Boolean(body.target?.tlsInsecure ?? prev.target.tlsInsecure) : false,
      },
      openMode,
      sendForwardedPrefix:
        body.sendForwardedPrefix !== undefined ? Boolean(body.sendForwardedPrefix) : prev.sendForwardedPrefix,
      autoRedirectOnLan:
        body.autoRedirectOnLan !== undefined ? Boolean(body.autoRedirectOnLan) : prev.autoRedirectOnLan,
      pinned,
      iconVersion: iconVer,
      iconUrl: `catalog/webapp-icons/${prev.key}.png?v=${iconVer}`,
      nativeProjectionUrl: pinned ? `/plugin/10001/${prev.key}/index.html#/` : null,
      lanProxyPreviewUrl: openMode !== 'redirect' ? `web-apps/${prev.key}/app${entryPath}` : null,
      updatedAt: Math.floor(Date.now() / 1000),
    };
    state.webApps = state.webApps.map((a, i) => (i === idx ? next : a));
    return jsonResponse({ ok: true, app: next, apps: state.webApps });
  }

  if (p === '/api/web-apps/pin' && req.method === 'POST') {
    const body = req.bodyJson<{ key?: string; pinned?: boolean }>();
    const target = state.webApps.find((a) => a.key === body.key);
    if (!target) return errorResponse('未找到目标 Web 应用卡片', 404);
    const pinned = Boolean(body.pinned);
    const updated: WebAppCardItem = {
      ...target,
      pinned,
      nativeProjectionUrl: pinned ? `/plugin/10001/${target.key}/index.html#/` : null,
    };
    state.webApps = state.webApps.map((a) => (a.key === target.key ? updated : a));
    return jsonResponse({ ok: true, app: updated, apps: state.webApps });
  }

  if (p === '/api/web-apps/delete' && req.method === 'POST') {
    const body = req.bodyJson<{ key?: string }>();
    const exists = state.webApps.some((a) => a.key === body.key);
    if (!exists) return errorResponse('未找到目标 Web 应用卡片', 404);
    state.webAppIcons.delete(body.key!);
    state.webApps = state.webApps.filter((a) => a.key !== body.key);
    return jsonResponse({ ok: true, deletedKey: body.key, apps: state.webApps });
  }

  return null;
}
