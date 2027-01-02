import type {
  NvrBatchDeviceOutcome,
  NvrCameraDraft,
  NvrDiscoveredCamera,
  NvrOnvifCredentials,
  NvrOnvifResolveResponse,
  NvrOnvifSelectionAction,
} from './nvrTypes';

export function applyOnvifResolveToDraft(
  draft: NvrCameraDraft,
  resolved: NvrOnvifResolveResponse,
  credentials: NvrOnvifCredentials,
): NvrCameraDraft {
  const username = credentials.username.trim();
  const password = credentials.password;
  const hasSub = Boolean(resolved.subUrl && resolved.subUrl.trim());
  const nextName = draft.name.trim() || resolved.device.suggestedName || `ONVIF ${resolved.device.ip}`;
  return {
    ...draft,
    name: nextName.slice(0, 60),
    mainUrl: resolved.mainUrl.trim(),
    mainUrlDirty: true,
    mainUsername: username,
    mainPassword: password,
    subUrl: hasSub ? resolved.subUrl.trim() : '',
    subUrlDirty: hasSub,
    subCleared: !hasSub,
    subUsername: hasSub ? username : '',
    subPassword: hasSub ? password : '',
  };
}

export function resolveBatchDeviceCredentials(
  deviceId: string,
  shared: NvrOnvifCredentials,
  overrides: Record<string, NvrOnvifCredentials>,
): NvrOnvifCredentials {
  const custom = overrides[deviceId];
  if (custom && (custom.username.trim() || custom.password)) {
    return {
      username: custom.username.trim(),
      password: custom.password,
    };
  }
  return {
    username: shared.username.trim(),
    password: shared.password,
  };
}

export function selectPendingBatchDevices(
  devices: readonly NvrDiscoveredCamera[],
  selectedIds: readonly string[],
  outcomes: Readonly<Record<string, NvrBatchDeviceOutcome>>,
): NvrDiscoveredCamera[] {
  return devices.filter(
    (dev) => selectedIds.includes(dev.id) && outcomes[dev.id]?.status !== 'saved',
  );
}

export function mergePendingBatchOutcomes(
  prevOutcomes: Readonly<Record<string, NvrBatchDeviceOutcome>>,
  pendingDevices: readonly Pick<NvrDiscoveredCamera, 'id'>[],
): Record<string, NvrBatchDeviceOutcome> {
  const next: Record<string, NvrBatchDeviceOutcome> = { ...prevOutcomes };
  for (const dev of pendingDevices) {
    next[dev.id] = { status: 'pending' };
  }
  return next;
}

export function resolveOnvifSelectionAction(
  selectedDevices: readonly Pick<NvrDiscoveredCamera, 'id'>[],
  outcomes: Readonly<Record<string, NvrBatchDeviceOutcome>>,
  activeResolveMode: 'single' | 'batch' | null = null,
): NvrOnvifSelectionAction {
  const count = selectedDevices.length;
  const isRetryOnly =
    count > 0 && selectedDevices.every((dev) => outcomes[dev.id]?.status === 'error');
  const mode: 'single' | 'batch' =
    activeResolveMode === 'batch' || count > 1 || isRetryOnly ? 'batch' : 'single';
  return { mode, isRetryOnly, count };
}

export function applyBatchDeviceOutcome(
  selectedIds: readonly string[],
  outcomes: Readonly<Record<string, NvrBatchDeviceOutcome>>,
  deviceId: string,
  outcome: NvrBatchDeviceOutcome,
): {
  selectedIds: string[];
  outcomes: Record<string, NvrBatchDeviceOutcome>;
} {
  return {
    selectedIds:
      outcome.status === 'saved'
        ? selectedIds.filter((id) => id !== deviceId)
        : [...selectedIds],
    outcomes: {
      ...outcomes,
      [deviceId]: outcome,
    },
  };
}
