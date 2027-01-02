import type {
  WebAppCardItem,
  WebAppContainerRef,
  WebAppOpenMode,
  WebAppScheme,
} from '../../../../frontend/src/lib/webApps';
import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import {
  buildDockerWebCandidates,
  buildInitialWebApps,
  DEMO_SAMPLE_FAVICON_PNG_B64,
  DEMO_WEB_APP_PRESETS,
} from './fixtures';

const WEB_APP_RESERVED_PORTS = [18119, 18443, 18080, 9302, 18124, 18127, 9303, 18120, 18123];

export class DemoWebAppsStore {
  private webApps: WebAppCardItem[] = [];
  private webAppIcons = new Map<string, string>();
  private nextWebAppId = 12003;

  reset(nowMs = Date.now()): void {
    this.webApps = buildInitialWebApps(nowMs);
    this.webAppIcons.clear();
    this.nextWebAppId = 12003;
  }

  getWebApps(): readonly WebAppCardItem[] {
    return this.webApps;
  }

  getIconDataUrl(key: string): string | null {
    const raw = this.webAppIcons.get(key);
    return raw ? `data:image/png;base64,${raw}` : null;
  }

  handle(req: DemoRequestContext): Response | null {
    const p = req.path;
    if (p === '/api/web-apps' && req.method === 'GET') {
      return jsonResponse({
        ok: true,
        apps: this.webApps,
        reservedPorts: WEB_APP_RESERVED_PORTS,
      });
    }
    if (p === '/api/web-apps/docker-candidates' && req.method === 'GET') {
      return jsonResponse({
        ok: true,
        available: true,
        reason: null,
        candidates: buildDockerWebCandidates(this.webApps),
        presets: DEMO_WEB_APP_PRESETS,
        reservedPorts: WEB_APP_RESERVED_PORTS,
      });
    }
    if (p === '/api/web-apps/probe' && req.method === 'POST') {
      const body = req.bodyJson<{ scheme?: WebAppScheme; port?: number; entryPath?: string }>();
      const port = Number(body.port || 0);
      if (WEB_APP_RESERVED_PORTS.includes(port)) {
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
      if (WEB_APP_RESERVED_PORTS.includes(port)) {
        return errorResponse(`端口 ${port} 已被保留占用`, 409);
      }
      if (
        this.webApps.some(
          (a) => a.target.scheme === scheme && a.target.port === port && a.target.entryPath === entryPath,
        )
      ) {
        return errorResponse(`已存在指向 ${scheme}://127.0.0.1:${port}${entryPath} 的卡片`, 409);
      }
      const id = this.nextWebAppId++;
      const key = `xmhubweb${id}`;
      if (typeof body.iconPngBase64 === 'string' && body.iconPngBase64.trim()) {
        this.webAppIcons.set(key, body.iconPngBase64.trim());
      } else {
        this.webAppIcons.delete(key);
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
      this.webApps = [...this.webApps, card];
      return jsonResponse({ ok: true, app: card, apps: this.webApps });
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
      const idx = this.webApps.findIndex((a) => a.key === body.key);
      if (idx < 0) return errorResponse('未找到目标 Web 应用卡片', 404);
      const prev = this.webApps[idx];
      const scheme: WebAppScheme = body.target?.scheme ?? prev.target.scheme;
      const port = Number(body.target?.port ?? prev.target.port);
      const entryPath = String(body.target?.entryPath ?? prev.target.entryPath);
      const openMode: WebAppOpenMode = body.openMode ?? prev.openMode;
      const pinned = body.pinned !== undefined ? Boolean(body.pinned) : prev.pinned;
      const iconVer = prev.iconVersion + (body.iconPngBase64 || body.resetIcon ? 1 : 0);
      if (typeof body.iconPngBase64 === 'string' && body.iconPngBase64.trim()) {
        this.webAppIcons.set(prev.key, body.iconPngBase64.trim());
      } else if (body.resetIcon) {
        this.webAppIcons.delete(prev.key);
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
      this.webApps = this.webApps.map((a, i) => (i === idx ? next : a));
      return jsonResponse({ ok: true, app: next, apps: this.webApps });
    }
    if (p === '/api/web-apps/pin' && req.method === 'POST') {
      const body = req.bodyJson<{ key?: string; pinned?: boolean }>();
      const target = this.webApps.find((a) => a.key === body.key);
      if (!target) return errorResponse('未找到目标 Web 应用卡片', 404);
      const pinned = Boolean(body.pinned);
      const updated: WebAppCardItem = {
        ...target,
        pinned,
        nativeProjectionUrl: pinned ? `/plugin/10001/${target.key}/index.html#/` : null,
      };
      this.webApps = this.webApps.map((a) => (a.key === target.key ? updated : a));
      return jsonResponse({ ok: true, app: updated, apps: this.webApps });
    }
    if (p === '/api/web-apps/delete' && req.method === 'POST') {
      const body = req.bodyJson<{ key?: string }>();
      const exists = this.webApps.some((a) => a.key === body.key);
      if (!exists) return errorResponse('未找到目标 Web 应用卡片', 404);
      this.webAppIcons.delete(body.key!);
      this.webApps = this.webApps.filter((a) => a.key !== body.key);
      return jsonResponse({ ok: true, deletedKey: body.key, apps: this.webApps });
    }
    return null;
  }
}
