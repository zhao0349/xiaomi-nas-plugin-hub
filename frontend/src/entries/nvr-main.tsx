import { NvrWorkbench } from '../workbenches/NvrWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';
import '../components/TimePicker.css';
import '../workbenches/nvr/nvrTimeline.css';
import '../workbenches/nvr/NvrRecordingsView.css';
import '../workbenches/nvr/NvrRecordingFilters.css';
import '../workbenches/nvr/NvrTimeZonePicker.css';
import '../workbenches/nvr/NvrRecordingRules.css';
import '../workbenches/nvr/NvrRecordingMode.css';

mountStandaloneWorkbench(
  {
    pluginId: 'nvr',
    label: '摄像头录像',
    icon: 'camera-video',
    port: 18124,
  },
  (executionMode) => <NvrWorkbench key={`nvr-${executionMode}`} executionMode={executionMode} />,
);
