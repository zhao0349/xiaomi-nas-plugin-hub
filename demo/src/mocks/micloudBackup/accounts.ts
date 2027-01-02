import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import {
  buildDemoDriveFoldersResponse,
  DEMO_ALBUMS_RESPONSE,
  DEMO_DATA_ROOT,
  DEMO_NOTE_SUMMARY_RESPONSE,
  DEMO_QR_SVG,
  DEMO_RECORDER_SUMMARY_RESPONSE,
  DEMO_TWOFA_METHODS,
  demoCaptchaImage,
} from './fixtures';
import {
  clearTaskRecords,
  formatDemoAccount,
  type DemoPasswordFlow,
  type MiCloudBackupState,
  type MockAccount,
} from './types';

function demoChallenge(flowId: string, flow: DemoPasswordFlow) {
  const availableChannels = DEMO_TWOFA_METHODS.filter((item) => !flow.followup || item.channel === 'email');
  const active = availableChannels.find((item) => item.channel === flow.channel) || availableChannels[0];
  const until = active.channel === 'device_push' ? 0 : flow.cooldowns?.[active.channel] || 0;
  const seconds = Math.ceil((until - Date.now()) / 1000);
  return {
    ok: true,
    status: 'twofa_required',
    flowId,
    ...active,
    challengeSent: !!flow.sent,
    availableChannels,
    ...(flow.sent && seconds > 0 ? { resendCooldownSec: seconds } : {}),
  };
}

// An explicit synthetic account fixture keeps the ordinary one-step demo intact.
function nextDemoChallenge(flowId: string, flow: DemoPasswordFlow) {
  if (flow.followup || !flow.account.toLowerCase().includes('2fa-chain')) return null;
  flow.followup = true;
  flow.sent = false;
  flow.channel = 'email';
  flow.cooldowns = {};
  flow.updatedAt = Date.now();
  return demoChallenge(flowId, flow);
}

function upsertLoggedInAccount(
  state: MiCloudBackupState,
  reloginId: string | undefined,
  loginMethod: 'password' | 'import',
  nickname: string,
): MockAccount {
  const now = Math.floor(Date.now() / 1000);
  const existingIdx = reloginId ? state.accounts.findIndex((a) => a.accountId === reloginId) : -1;
  if (existingIdx >= 0) {
    const updated: MockAccount = {
      ...state.accounts[existingIdx],
      status: 'ok',
      loginMethod,
      lastCheckAt: now,
      lastError: '',
    };
    state.accounts[existingIdx] = updated;
    return updated;
  }
  const created: MockAccount = {
    accountId: `mi_demo_${state.seq++}`,
    maskedUserId: '***7777',
    nickname,
    status: 'ok',
    loginMethod,
    quotaUsedBytes: 8 * 1024 ** 3,
    quotaTotalBytes: 50 * 1024 ** 3,
    quotaLevel: 'FirstLevel',
    quotaStatus: 'none',
    e2eeStatus: 'close',
    e2eeUnlocked: true,
    maxAppKeyVersion: null,
    localMaxAppKeyVersion: null,
    lastCheckAt: now,
    lastError: '',
  };
  state.accounts.push(created);
  return created;
}

export function handleMiCloudAccountRoutes(
  state: MiCloudBackupState,
  req: DemoRequestContext,
): Response | null {
  const p = req.path;
  const m = req.method;

  if (m === 'GET' && p === '/api/accounts') {
    return jsonResponse({
      ok: true,
      accounts: state.accounts.map((acct) => formatDemoAccount(state, acct)),
    });
  }

  if (m === 'GET' && p === '/api/accounts/albums') {
    return jsonResponse(DEMO_ALBUMS_RESPONSE);
  }

  if (m === 'GET' && p === '/api/accounts/recorder-summary') {
    return jsonResponse(DEMO_RECORDER_SUMMARY_RESPONSE);
  }

  if (m === 'GET' && p === '/api/accounts/drive-folders') {
    return jsonResponse(buildDemoDriveFoldersResponse(Math.floor(Date.now() / 1000)));
  }

  if (m === 'GET' && p === '/api/accounts/note-summary') {
    return jsonResponse(DEMO_NOTE_SUMMARY_RESPONSE);
  }

  if (m === 'GET' && p === '/api/storage/dirs') {
    const parent = (req.searchParams.get('parent') || DEMO_DATA_ROOT).replace(/\/+$/, '');
    const prefix = `${parent}/`;
    const dirs = Array.from(state.dirs).filter((d) => {
      if (!d.startsWith(prefix)) return false;
      const rest = d.slice(prefix.length);
      return rest.length > 0 && !rest.includes('/');
    });
    return jsonResponse({ ok: true, root: DEMO_DATA_ROOT, parent, directories: dirs.sort() });
  }

  if (m === 'POST' && p === '/api/storage/mkdir') {
    const body = req.bodyJson<{ parent?: string; name?: string }>();
    const parent = (body.parent || DEMO_DATA_ROOT).replace(/\/+$/, '');
    const name = String(body.name || '').trim();
    if (!name || name.startsWith('.') || /[\\/]/.test(name)) {
      return errorResponse('目录名不合法', 400, { errorCode: 'INVALID_SUBFOLDER_NAME' });
    }
    const full = `${parent}/${name}`;
    state.dirs.add(full);
    return jsonResponse({
      ok: true,
      path: full,
      directories: Array.from(state.dirs).filter((d) => d.startsWith(`${parent}/`)),
    });
  }

  if (m === 'POST' && p === '/api/accounts/login-qr/start') {
    const body = req.bodyJson<{ reloginAccountId?: string }>();
    const flowId = `demo_qr_${state.seq++}`;
    state.qrFlows.set(flowId, { polls: 0, createdAt: Date.now(), reloginId: body.reloginAccountId });
    return jsonResponse({
      ok: true,
      flowId,
      status: 'waiting',
      qrDataUrl: DEMO_QR_SVG,
      loginUrl: `https://account.xiaomi.com/pass/serviceLogin?demo=${flowId}`,
      timeoutSec: 300,
    });
  }

  if (m === 'GET' && p === '/api/accounts/login-qr/status') {
    const flowId = req.searchParams.get('flowId') || '';
    const flow = state.qrFlows.get(flowId);
    if (!flow) return errorResponse('扫码会话不存在', 404, { errorCode: 'QR_FLOW_NOT_FOUND' });
    flow.polls += 1;
    if (flow.polls === 1) return jsonResponse({ ok: true, flowId, status: 'waiting', error: null, account: null });
    if (flow.polls === 2) return jsonResponse({ ok: true, flowId, status: 'scanned', error: null, account: null });
    state.qrFlows.delete(flowId);
    const now = Math.floor(Date.now() / 1000);
    const existingIdx = flow.reloginId
      ? state.accounts.findIndex((a) => a.accountId === flow.reloginId)
      : -1;
    let savedAcct: MockAccount;
    if (existingIdx >= 0) {
      savedAcct = {
        ...state.accounts[existingIdx],
        status: 'ok',
        loginMethod: 'qr',
        lastCheckAt: now,
        lastError: '',
      };
      state.accounts[existingIdx] = savedAcct;
    } else {
      savedAcct = {
        accountId: flow.reloginId || `mi_demo_${state.seq++}`,
        maskedUserId: '***8888',
        nickname: '新扫码账号（演示）',
        status: 'ok',
        loginMethod: 'qr',
        quotaUsedBytes: 5 * 1024 ** 3,
        quotaTotalBytes: 50 * 1024 ** 3,
        quotaLevel: 'FirstLevel',
        quotaStatus: 'none',
        e2eeStatus: 'open',
        e2eeUnlocked: false,
        maxAppKeyVersion: '1000000000000001',
        localMaxAppKeyVersion: null,
        lastCheckAt: now,
        lastError: '',
      };
      state.accounts.push(savedAcct);
    }
    return jsonResponse({
      ok: true,
      flowId,
      status: 'completed',
      error: null,
      account: formatDemoAccount(state, savedAcct),
    });
  }

  if (m === 'POST' && p === '/api/accounts/login-qr/cancel') {
    const body = req.bodyJson<{ flowId?: string }>();
    if (body.flowId) state.qrFlows.delete(body.flowId);
    return jsonResponse({ ok: true, cancelled: true });
  }

  if (m === 'POST' && p === '/api/accounts/login-password/captcha-refresh') {
    const body = req.bodyJson<{ flowId?: string }>();
    const flowId = String(body.flowId || '').trim();
    const flow = state.passwordFlows.get(flowId);
    if (!flow || flow.phase !== 'captcha' || Date.now() - flow.updatedAt > 600000) {
      state.passwordFlows.delete(flowId);
      return errorResponse('登录验证会话已失效，请重新登录', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
    }
    flow.code = `D${String(state.seq++).padStart(3, '0')}`;
    flow.updatedAt = Date.now();
    return jsonResponse({ ok: true, flowId, captchaDataUrl: demoCaptchaImage(flow.code) });
  }

  if (m === 'POST' && p === '/api/accounts/login-password/cancel') {
    const body = req.bodyJson<{ flowId?: string }>();
    if (body.flowId) state.passwordFlows.delete(String(body.flowId).trim());
    return jsonResponse({ ok: true, cancelled: true });
  }

  if (m === 'POST' && p === '/api/accounts/login-password/twofa-select') {
    const body = req.bodyJson<{ flowId?: string; channel?: string }>();
    const flowId = String(body.flowId || '').trim();
    const channel = String(body.channel || '').trim() as 'device_push' | 'phone' | 'email';
    const flow = state.passwordFlows.get(flowId);
    if (!flow || flow.phase !== 'twofa' || Date.now() - flow.updatedAt > 600000) {
      state.passwordFlows.delete(flowId);
      return errorResponse('登录验证会话已失效，请重新登录', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
    }
    if (!demoChallenge(flowId, flow).availableChannels.some((c) => c.channel === channel)) {
      return errorResponse('所选二次验证方式不可用', 400, { errorCode: 'LOGIN_INVALID_INPUT' });
    }
    const priorTicket = flow.sent === true && (flow.channel === 'phone' || flow.channel === 'email');
    flow.updatedAt = Date.now();
    if (channel === 'phone' || channel === 'email') {
      flow.cooldowns ??= {};
      const remaining = Math.ceil(((flow.cooldowns[channel] || 0) - flow.updatedAt) / 1000);
      if (remaining > 0) {
        const error = `二次验证码发送过于频繁，请等待 ${remaining} 秒后重试`;
        if (priorTicket) {
          return jsonResponse({
            ...demoChallenge(flowId, flow),
            ...(flow.channel !== channel ? { sendError: error + '。可尝试输入此前收到的验证码' } : {}),
          });
        }
        flow.channel = channel;
        flow.sent = false;
        flow.pushPolls = 0;
        return errorResponse(error, 429, { errorCode: 'LOGIN_2FA_SEND_FAILED' });
      }
      flow.cooldowns[channel] = flow.updatedAt + 30_000;
    }
    flow.channel = channel;
    flow.sent = true;
    flow.pushPolls = 0;
    return jsonResponse(demoChallenge(flowId, flow));
  }

  if (m === 'GET' && p === '/api/accounts/login-password/twofa-status') {
    const flowId = (req.searchParams.get('flowId') || '').trim();
    const flow = state.passwordFlows.get(flowId);
    if (!flow || flow.phase !== 'twofa' || Date.now() - flow.updatedAt > 600000) {
      state.passwordFlows.delete(flowId);
      return errorResponse('登录验证会话已失效，请重新登录', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
    }
    if (flow.followup && !flow.sent) {
      return jsonResponse({
        ok: true,
        flowId,
        channel: flow.channel,
        status: 'twofa_required',
        challenge: demoChallenge(flowId, flow),
        error: null,
        account: null,
      });
    }
    if (!flow.sent || flow.channel !== 'device_push') {
      return jsonResponse({ ok: true, flowId, channel: flow.channel, status: 'idle', error: null, account: null });
    }
    flow.pushPolls = (flow.pushPolls || 0) + 1;
    if (flow.pushPolls < 2) {
      return jsonResponse({
        ok: true,
        flowId,
        channel: flow.channel || 'device_push',
        status: 'waiting',
        error: null,
        account: null,
      });
    }
    const next = nextDemoChallenge(flowId, flow);
    if (next) {
      return jsonResponse({
        ok: true,
        flowId,
        channel: flow.channel,
        status: 'twofa_required',
        challenge: next,
        error: null,
        account: null,
      });
    }
    const reloginId = flow.reloginId;
    state.passwordFlows.delete(flowId);
    const savedAcct = upsertLoggedInAccount(state, reloginId, 'password', '密码登录账号（演示）');
    return jsonResponse({
      ok: true,
      flowId,
      channel: 'device_push',
      status: 'completed',
      error: null,
      account: formatDemoAccount(state, savedAcct),
    });
  }

  if (m === 'POST' && p === '/api/accounts/login-password/verify') {
    const body = req.bodyJson<{ flowId?: string; code?: string }>();
    const flowId = String(body.flowId || '').trim();
    const flow = state.passwordFlows.get(flowId);
    if (!flow || flow.phase !== 'twofa' || Date.now() - flow.updatedAt > 600000) {
      state.passwordFlows.delete(flowId);
      return errorResponse('登录验证会话已失效，请重新登录', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
    }
    if (!flow.sent || flow.channel === 'device_push') {
      return errorResponse('请先选择验证方式并发送验证码', 400, { errorCode: 'LOGIN_INVALID_INPUT' });
    }
    if (String(body.code || '').trim() !== '123456') {
      return errorResponse('二次验证码错误或已过期，请核对后重试（演示验证码：123456）', 400, {
        errorCode: 'LOGIN_2FA_WRONG',
      });
    }
    const next = nextDemoChallenge(flowId, flow);
    if (next) return jsonResponse(next);
    const reloginId = flow.reloginId;
    state.passwordFlows.delete(flowId);
    const savedAcct = upsertLoggedInAccount(state, reloginId, 'password', '密码登录账号（演示）');
    return jsonResponse({ ok: true, status: 'completed', account: formatDemoAccount(state, savedAcct) });
  }

  if (m === 'POST' && (p === '/api/accounts/login-password/start' || p === '/api/accounts/import-credentials')) {
    const body = req.bodyJson<{
      reloginAccountId?: string;
      account?: string;
      password?: string;
      flowId?: string;
      captchaCode?: string;
    }>();
    const loginMethod = p.includes('import') ? 'import' : 'password';
    let reloginId = body.reloginAccountId;
    if (loginMethod === 'password') {
      const account = String(body.account || '').trim();
      if (!account || !body.password) {
        return errorResponse('请输入小米账号和密码', 400, { errorCode: 'LOGIN_INVALID_INPUT' });
      }
      for (const [fid, candidate] of state.passwordFlows) {
        if (Date.now() - candidate.updatedAt > 600000) state.passwordFlows.delete(fid);
      }
      const suppliedFlowId = String(body.flowId || '').trim();
      if (!suppliedFlowId) {
        // Demo always exposes the optional CAPTCHA UI; no actual credentials
        // are sent or saved and the password need not be a real password.
        const flowId = `demo_pw_${state.seq++}`;
        const code = `D${String(state.seq++).padStart(3, '0')}`;
        if (state.passwordFlows.size >= 32) {
          const oldest = state.passwordFlows.keys().next().value;
          if (oldest) state.passwordFlows.delete(oldest);
        }
        state.passwordFlows.set(flowId, { account, code, updatedAt: Date.now(), reloginId, phase: 'captcha' });
        return jsonResponse({ ok: true, status: 'captcha_required', flowId, captchaDataUrl: demoCaptchaImage(code) });
      }
      const flow = state.passwordFlows.get(suppliedFlowId);
      if (!flow || flow.phase !== 'captcha' || flow.account !== account || flow.reloginId !== reloginId) {
        return errorResponse('登录验证会话已失效，请重新登录', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
      }
      if (String(body.captchaCode || '').trim() !== flow.code) {
        flow.code = `D${String(state.seq++).padStart(3, '0')}`;
        flow.updatedAt = Date.now();
        return jsonResponse({
          ok: true,
          status: 'captcha_required',
          flowId: suppliedFlowId,
          captchaDataUrl: demoCaptchaImage(flow.code),
        });
      }
      if (account.toLowerCase().includes('2fa')) {
        flow.phase = 'twofa';
        flow.channel = 'device_push';
        flow.sent = false;
        flow.pushPolls = 0;
        flow.updatedAt = Date.now();
        return jsonResponse(demoChallenge(suppliedFlowId, flow));
      }
      reloginId = flow.reloginId;
      state.passwordFlows.delete(suppliedFlowId);
    }
    const savedAcct = upsertLoggedInAccount(
      state,
      reloginId,
      loginMethod,
      p.includes('import') ? '导入账号（演示）' : '密码登录账号（演示）',
    );
    return jsonResponse({ ok: true, status: 'completed', account: formatDemoAccount(state, savedAcct) });
  }

  if (m === 'POST' && p === '/api/accounts/refresh') {
    const body = req.bodyJson<{ accountId?: string }>();
    const acct = state.accounts.find((a) => a.accountId === body.accountId);
    if (!acct) return errorResponse('账号不存在', 404, { errorCode: 'ACCOUNT_NOT_FOUND' });
    acct.lastCheckAt = Math.floor(Date.now() / 1000);
    return jsonResponse({ ok: true, account: formatDemoAccount(state, acct) });
  }

  if (m === 'POST' && p === '/api/accounts/delete') {
    const body = req.bodyJson<{ accountId?: string; deleteTasks?: boolean }>();
    state.accounts = state.accounts.filter((a) => a.accountId !== body.accountId);
    for (const task of state.tasks.filter((t) => t.accountId === body.accountId)) {
      clearTaskRecords(state, task.id);
    }
    if (body.deleteTasks !== false) {
      state.tasks = state.tasks.filter((t) => t.accountId !== body.accountId);
    } else {
      state.tasks = state.tasks.map((t) =>
        t.accountId === body.accountId
          ? {
              ...t,
              enabled: false,
              rebuildPending: false,
              runtimeState: 'idle',
              progress: null,
              syncedCount: 0,
              failedCount: 0,
              lastVerifySummary: null,
            }
          : t,
      );
    }
    return jsonResponse({ ok: true, deleted: true, deletedTaskIds: [] });
  }

  if (m === 'POST' && p === '/api/accounts/e2ee/push') {
    return jsonResponse({ ok: true, pushed: true });
  }

  if (m === 'POST' && p === '/api/accounts/e2ee/unlock') {
    const body = req.bodyJson<{ accountId?: string; code?: string }>();
    if (!/^\d{6}$/.test(String(body.code || '').trim())) {
      return errorResponse('请输入 6 位纯数字验证码', 400, { errorCode: 'E2EE_INVALID_CODE' });
    }
    const acct = state.accounts.find((a) => a.accountId === body.accountId);
    if (!acct) return errorResponse('账号不存在', 404, { errorCode: 'ACCOUNT_NOT_FOUND' });
    acct.e2eeUnlocked = true;
    acct.localMaxAppKeyVersion = acct.maxAppKeyVersion;
    return jsonResponse({ ok: true, account: formatDemoAccount(state, acct) });
  }

  return null;
}
