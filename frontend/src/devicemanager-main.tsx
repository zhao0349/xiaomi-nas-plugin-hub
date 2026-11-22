import {
  mountHyperGlassDeviceManager,
  registerGlobalDeviceManagerMount,
} from './DeviceManagerApp';
import './index.css';

registerGlobalDeviceManagerMount();

if (typeof document !== 'undefined') {
  const engine = document
    .querySelector<HTMLMetaElement>('meta[name="dm-ui-engine"]')
    ?.content?.trim();
  const shell = document.querySelector<HTMLElement>('.dm-shell');
  if (engine === 'react-hyperglass' && shell) {
    const marketPath = document.querySelector<HTMLMetaElement>('meta[name="plugin-market-path"]')?.content;
    mountHyperGlassDeviceManager(document, {
      onReturn: marketPath && /^\/(?:plugin\/u?\d+\/pluginhub\/)?$/.test(marketPath)
        ? () => window.location.assign(marketPath)
        : undefined,
    });
  }
}
