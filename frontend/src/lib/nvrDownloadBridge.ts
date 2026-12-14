import {
  detectNasDownloadPlatform,
  dispatchNasDownload,
  extractWebdavAliasRoot,
  joinAliasRootAndFileServicePath,
  triggerBrowserStreamingDownload,
  type NasAppCallbackDispatcher,
  type NasAndroidWebViewLike,
  type NasDownloadDispatchResult,
  type NasDownloadPlatform,
  type NasFlutterInAppWebViewLike,
  type NasMicroAppBridgeLike,
  type NasWindowBridgeEnv,
} from './nasDownload';
import { resolveNvrMediaUrl, type NvrCapabilities, type NvrDownloadBridgeCapabilities, type NvrPrepareDownloadResponse } from './nvrState';
import { workbenchApiPostBinary, type WorkbenchRuntimeContext } from './workbenchClient';
import type { NasPreparedNativeFile } from './nasDownload';

export type NvrClientPlatform = NasDownloadPlatform;
export type NvrMicroAppBridgeLike = NasMicroAppBridgeLike;
export type NvrFlutterInAppWebViewLike = NasFlutterInAppWebViewLike;
export type NvrAndroidWebViewLike = NasAndroidWebViewLike;
export type NvrAppCallbackDispatcher = NasAppCallbackDispatcher;
export type NvrWindowBridgeEnv = NasWindowBridgeEnv;

export interface NvrDownloadDispatchResult {
  ok: boolean;
  state: 'called' | 'acknowledged' | 'failed';
  platform: NvrClientPlatform;
  dispatchedVia: 'android_normal_download' | 'windows_micro_app' | 'browser_http' | 'none';
  message: string;
  error: string | null;
  fallbackBrowserUrl: string | null;
}

export {
  extractWebdavAliasRoot,
  joinAliasRootAndFileServicePath,
  triggerBrowserStreamingDownload,
};

export function detectNvrClientPlatform(
  win?: NvrWindowBridgeEnv | null,
  ctxBasePath?: string,
): NvrClientPlatform {
  return detectNasDownloadPlatform(win, ctxBasePath);
}

function normalizeNvrVia(
  via: NasDownloadDispatchResult['dispatchedVia'],
): NvrDownloadDispatchResult['dispatchedVia'] {
  return via === 'browser_blob' ? 'none' : via;
}

export async function dispatchNvrPreparedDownload(options: {
  prepared: NvrPrepareDownloadResponse;
  ctx: Pick<WorkbenchRuntimeContext, 'basePath' | 'assetBase'>;
  capabilities?: Partial<NvrCapabilities> | null;
  win?: NvrWindowBridgeEnv | null;
  fetchImpl?: typeof fetch;
}): Promise<NvrDownloadDispatchResult> {
  const { prepared, ctx, capabilities, win, fetchImpl } = options;
  const browserDownloadUrl = resolveNvrMediaUrl(
    ctx,
    prepared.browserDownloadUrl,
    capabilities?.mediaBasePath,
  );
  const res = await dispatchNasDownload({
    filename: prepared.filename,
    browserDownloadUrl,
    nativeFile: prepared,
    ctx,
    capabilities: capabilities?.downloadBridge,
    win,
    fetchImpl,
  });
  return {
    ...res,
    dispatchedVia: normalizeNvrVia(res.dispatchedVia),
  };
}

const MAX_SNAPSHOT_UPLOAD_BYTES = 8 * 1024 * 1024;

export async function dispatchNvrSnapshotDownload(options: {
  filename: string;
  blob: Blob;
  runtimeCtx: WorkbenchRuntimeContext | null;
  downloadBridge?: Partial<NvrDownloadBridgeCapabilities> | null;
  win?: NvrWindowBridgeEnv | null;
  fetchImpl?: typeof fetch;
}): Promise<NasDownloadDispatchResult> {
  const { filename, blob, runtimeCtx, downloadBridge, win, fetchImpl } = options;
  return dispatchNasDownload({
    filename,
    blob,
    capabilities: downloadBridge,
    ctx: runtimeCtx,
    win,
    fetchImpl,
    prepareNativeFile: async () => {
      if (!runtimeCtx) {
        throw new Error('未获取到 NVR 工作台上下文，请重新打开插件');
      }
      if (blob.size > MAX_SNAPSHOT_UPLOAD_BYTES) {
        throw new Error('抓拍图片超过 8 MiB 上限，无法暂存下载');
      }
      const prep = await workbenchApiPostBinary<NasPreparedNativeFile>(
        runtimeCtx,
        `/api/snapshots/prepare-download?filename=${encodeURIComponent(filename)}`,
        blob,
        'image/png',
        { timeoutMs: 30_000, fetchImpl },
      );
      if (!prep.ok || !prep.data) {
        throw new Error(prep.error || '准备抓拍下载文件失败');
      }
      return prep.data;
    },
  });
}
