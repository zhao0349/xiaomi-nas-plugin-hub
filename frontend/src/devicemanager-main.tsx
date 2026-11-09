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
    mountHyperGlassDeviceManager(document, {});
  }
}
