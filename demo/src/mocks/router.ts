import { CloudSyncMock } from './cloudSyncMock';
import { DeviceManagerMock } from './deviceManagerMock';
import { DockerMock } from './dockerMock';
import { DownloadMock } from './downloadMock';
import { HubStoreMock } from './hubStoreMock';
import { MiCloudBackupMock } from './micloudBackupMock';
import { NvrMock } from './nvrMock';
import { PcBackupMock } from './pcBackupMock';
import { SongloftMock } from './songloftMock';
import { errorResponse, parseJsonSafe, type DemoEndpointHandler, type DemoRequestContext } from './types';
import { WebdavMock } from './webdavMock';

export interface DemoFetchInput {
  method?: string;
  headers?: Record<string, string>;
  bodyText?: string;
  bodyBytesLength?: number;
  signal?: AbortSignal;
}

const PLUGIN_ROUTE_REGEX = /\/demo\/(devicemanager|dockerctl|nvr|songloft|pcbackup|webdav|qbittorrent|motrix|115sync|aliyundrivesync|micloudbackup)(\/.*)?$/;
const HUB_API_REGEX = /(\/api\/.*)$/;

function parseTarget(rawUrl: string): {
  pluginId: string | null;
  subPath: string;
  searchParams: URLSearchParams;
} | null {
  try {
    const parsed = new URL(rawUrl, 'https://demo.local/');
    const pluginMatch = parsed.pathname.match(PLUGIN_ROUTE_REGEX);
    if (pluginMatch) {
      return {
        pluginId: pluginMatch[1],
        subPath: pluginMatch[2] || '/',
        searchParams: parsed.searchParams,
      };
    }
    const hubApiMatch = parsed.pathname.match(HUB_API_REGEX);
    if (hubApiMatch) {
      return {
        pluginId: null,
        subPath: hubApiMatch[1],
        searchParams: parsed.searchParams,
      };
    }
  } catch {
    return null;
  }
  return null;
}

export class DemoBackendRouter {
  readonly hubStore = new HubStoreMock();
  readonly plugins: Record<string, DemoEndpointHandler>;

  constructor() {
    const onNotify = (payload: Record<string, unknown>) => {
      this.hubStore.publishPluginNotification(payload);
    };
    this.plugins = {
      devicemanager: new DeviceManagerMock(),
      songloft: new SongloftMock(),
      dockerctl: new DockerMock(onNotify),
      nvr: new NvrMock(onNotify),
      pcbackup: new PcBackupMock(),
      webdav: new WebdavMock(),
      qbittorrent: new DownloadMock('qbittorrent', onNotify),
      motrix: new DownloadMock('motrix', onNotify),
      '115sync': new CloudSyncMock('115sync'),
      aliyundrivesync: new CloudSyncMock('aliyundrivesync'),
      micloudbackup: new MiCloudBackupMock(onNotify, undefined, id => this.hubStore.removePluginNotification(id, 'micloudbackup')),
    };
  }

  canHandle(rawUrl: string): boolean {
    return parseTarget(rawUrl) !== null;
  }

  reset(): void {
    this.hubStore.reset();
    for (const handler of Object.values(this.plugins)) {
      handler.reset();
    }
  }

  async handleFetch(rawUrl: string, input: DemoFetchInput = {}): Promise<Response> {
    const resolved = parseTarget(rawUrl);
    if (!resolved) {
      return errorResponse(`Unmatched demo route: ${rawUrl}`, 404);
    }

    const bodyText = input.bodyText ?? '';
    const ctx: DemoRequestContext = {
      method: (input.method ?? 'GET').toUpperCase(),
      path: resolved.subPath,
      searchParams: resolved.searchParams,
      rawUrl,
      headers: input.headers ?? {},
      bodyText,
      bodyBytesLength: input.bodyBytesLength ?? bodyText.length,
      bodyJson: <T = Record<string, unknown>>() => parseJsonSafe<T>(bodyText),
      signal: input.signal,
    };

    if (resolved.pluginId === null) {
      return this.hubStore.handle(ctx);
    }
    const handler = this.plugins[resolved.pluginId];
    if (!handler) {
      return errorResponse(`Unknown plugin route: ${resolved.pluginId}`, 404);
    }
    return handler.handle(ctx);
  }
}
