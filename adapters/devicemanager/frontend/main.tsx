import {
  mountHyperGlassDeviceManager,
  registerGlobalDeviceManagerMount,
} from './DeviceManagerApp';
import { detectFrontendHostChannel } from '../../../frontend/src/lib/navigation';
import { normalizeSafeAssetBase, readMicroAppPublicPath } from '../../../frontend/src/lib/workbenchClient';
import './DeviceManagerApp.css';
import './components/UpsMonitorConnection.css';

registerGlobalDeviceManagerMount();

if (typeof document !== 'undefined') {
  const engine = document
    .querySelector<HTMLMetaElement>('meta[name="dm-ui-engine"]')
    ?.content?.trim();
  const shell = document.querySelector<HTMLElement>('.dm-shell');
  if (engine === 'react-hyperglass' && shell) {
    const marketPath = document.querySelector<HTMLMetaElement>('meta[name="plugin-market-path"]')?.content;
    const isDesktopApp = detectFrontendHostChannel() === 'desktop_micro_app';
    const assetBase = normalizeSafeAssetBase(readMicroAppPublicPath()) || undefined;
    mountHyperGlassDeviceManager(document, {
      assetBase,
      marketPath,
      onReturn:
        !isDesktopApp && marketPath && /^\/(?:plugin\/u?\d+\/pluginhub\/)?$/.test(marketPath)
          ? () => window.location.assign(marketPath)
          : undefined,
    });
  }
}
