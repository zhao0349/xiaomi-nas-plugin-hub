import { NvrWorkbench } from './NvrWorkbench';
import { mountStandaloneWorkbench } from '../../../frontend/src/workbenches/WorkbenchShell';
import '../../../frontend/src/components/TimePicker.css';
import './components/NvrWorkbench.css';
import './components/nvrPlayerControls.css';
import './components/nvrTimeline.css';
import './components/NvrRecordingsView.css';
import './components/NvrRecordingFilters.css';
import './components/NvrTimeZonePicker.css';
import './components/NvrRecordingRules.css';
import './components/NvrRecordingMode.css';

mountStandaloneWorkbench(
  {
    pluginId: 'nvr',
    label: '摄像头录像',
    icon: 'camera-video',
    port: 18124,
  },
  () => <NvrWorkbench />,
);
