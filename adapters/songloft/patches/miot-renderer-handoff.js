// The LAN player already owns the transport. Retire only the corresponding
// single-speaker queue without sending a Stop or Pause to the speaker.
const hubMacSyncPromises = new Map();
const hubMacSyncCooldownUntil = new Map();
const HUB_MAC_SYNC_COOLDOWN_MS = 60 * 1000;

function hubRendererMac(raw) {
  const mac = String(raw || "").toLowerCase().replace(/[:-]/g, "");
  return /^[0-9a-f]{12}$/.test(mac) && mac !== "000000000000" && mac !== "ffffffffffff" ? mac : "";
}

function hubIsSingleTarget(managers, accountId, deviceId) {
  const resolved = managers?.resolveTargetSync?.(accountId, deviceId);
  if (resolved) return resolved.targets.length === 1;
  const manager = managers?.get?.(accountId, deviceId);
  return !manager || manager.getTargets().length === 1;
}

async function hubEnsureRendererMacs(config, service, targetAccountId, timeoutMs = 0) {
  if (!config || !service) return;
  const accounts = await config.getAccounts();
  const tasks = [];
  for (const account of accounts) {
    if (targetAccountId && account.id !== targetAccountId) continue;
    if (!service.getClient?.(account.id)) continue;
    const devices = account.devices || [];
    const needs = devices.length === 0 || devices.some(device => !hubRendererMac(device.hub_renderer_mac));
    if (!needs) continue;
    const now = Date.now();
    let pending = hubMacSyncPromises.get(account.id);
    if (!pending) {
      if ((hubMacSyncCooldownUntil.get(account.id) || 0) > now) continue;
      pending = Promise.resolve()
        .then(() => service.getDevices(account.id))
        .then(() => {
          hubMacSyncCooldownUntil.set(account.id, Date.now() + HUB_MAC_SYNC_COOLDOWN_MS);
        })
        .catch(() => {
          // Leave cooldown unset on rejected sync so the next handoff can retry.
        })
        .finally(() => {
          if (hubMacSyncPromises.get(account.id) === pending) {
            hubMacSyncPromises.delete(account.id);
          }
        });
      hubMacSyncPromises.set(account.id, pending);
    }
    tasks.push(pending);
  }
  if (!tasks.length) return;
  const all = Promise.all(tasks);
  if (timeoutMs > 0) {
    let timer;
    try {
      await Promise.race([all, new Promise(done => { timer = setTimeout(done, timeoutMs); })]);
    } finally {
      if (timer !== undefined) clearTimeout(timer);
    }
  } else {
    await all;
  }
}

async function hubFindCloudByMac(managers, config, service, rawMac, timeoutMs = 2500) {
  const mac = hubRendererMac(rawMac);
  if (!mac) return [];
  const collect = accounts => {
    const found = [];
    for (const account of accounts || []) {
      for (const device of account.devices || []) {
        if (hubRendererMac(device.hub_renderer_mac) !== mac) continue;
        if (!hubIsSingleTarget(managers, account.id, device.device_id)) continue;
        found.push({ accountId: account.id, deviceId: device.device_id, device });
      }
    }
    return found;
  };
  let matches = collect(await config.getAccounts());
  if (!matches.length) {
    await hubEnsureRendererMacs(config, service, undefined, timeoutMs);
    matches = collect(await config.getAccounts());
  }
  return matches;
}

async function hubRendererForDevice(managers, config, service, accountId, deviceId) {
  if (!accountId || !deviceId || !hubIsSingleTarget(managers, accountId, deviceId)) return "";
  let device = (await config.getDevices(accountId)).find(item => item.device_id === deviceId);
  let mac = hubRendererMac(device?.hub_renderer_mac);
  if (!mac) {
    await hubEnsureRendererMacs(config, service, accountId, 2500);
    device = (await config.getDevices(accountId)).find(item => item.device_id === deviceId);
    mac = hubRendererMac(device?.hub_renderer_mac);
  }
  return mac;
}

async function hubCloudActiveForMac(managers, config, service, rawMac) {
  const matches = await hubFindCloudByMac(managers, config, service, rawMac, 2500);
  for (const { accountId, deviceId } of matches) {
    const manager = managers.get(accountId, deviceId);
    if (!manager || manager.getTargets().length !== 1) continue;
    const status = manager.getStatus();
    if (status.state === "playing") {
      return {
        active: true,
        mode: "cloud",
        state: "playing",
        songTitle: status.current_song?.title || "",
        accountId,
        deviceId,
      };
    }
  }
  return { active: false };
}

async function hubReleaseToDlna(managers, config, service, rawMac, cached, inflight, rawInflight) {
  const matches = await hubFindCloudByMac(managers, config, service, rawMac, 2500);
  for (const { accountId, deviceId, device } of matches) {
    const key = accountId + ":" + deviceId;
    hubStatusContexts.delete(key);
    cached?.delete(key);
    inflight?.delete(key);
    rawInflight?.delete(key);
    const manager = managers.get(accountId, deviceId);
    if (manager) {
      if (manager.getTargets().length !== 1) continue;
      manager.prepareForNewPlayback();
      manager.playbackEpoch = (manager.playbackEpoch || 0) + 1;
      manager.hubPausedSeek = null;
      manager.hubStream = null;
      manager.streamStartedAtMs = 0;
      manager.hubSeekYielded = true;
      await manager.persistState();
    } else if (device.resume_state || device.hub_resume_seek_pending) {
      await config.updateDevice(accountId, deviceId, {
        resume_state: "",
        resume_position_sec: 0,
        resume_at_ms: 0,
        resume_song_id: 0,
        resume_seek_offset_sec: 0,
        hub_resume_seek_pending: false,
      }).catch(() => {});
    }
  }
}

function hubYieldedStatus(manager, volume) {
  return {
    ...manager.getStatus(),
    state: "idle",
    current_song: undefined,
    playlist_id: 0,
    playlist_name: "",
    duration: 0,
    position: 0,
    measurement: null,
    positionEstimated: false,
    volume: volume ?? -1,
  };
}
