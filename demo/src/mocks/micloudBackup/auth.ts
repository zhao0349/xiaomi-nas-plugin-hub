import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import { DEMO_QR_SVG, type MockAccount } from './fixtures';

interface DemoPasswordFlow {
  account: string;
  code: string;
  updatedAt: number;
  reloginId?: string;
  phase: 'captcha' | 'twofa';
  channel?: 'device_push' | 'device_code' | 'phone' | 'email';
  sent?: boolean;
  pushPolls?: number;
  followup?: boolean;
  cooldowns?: Partial<Record<'phone' | 'email', number>>;
}

const demoTwofaMethods = [
  { channel: 'device_push', label: '其他小米设备确认', maskedTarget: 'Xiaomi 14 Pro (演示)', devices: ['Xiaomi 14 Pro (演示)'] },
  { channel: 'phone', label: '手机短信验证码', maskedTarget: '138****0000', devices: [] },
  { channel: 'email', label: '邮箱验证码', maskedTarget: 'd***@example.com', devices: [] },
] as const;

// Synthetic demo challenge only: never requests or solves Xiaomi's real CAPTCHA.
function demoCaptchaImage(code: string): string {
  return (
    'data:image/svg+xml;base64,' +
    btoa(
      '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="44" viewBox="0 0 128 44">' +
        '<rect width="128" height="44" rx="6" fill="#eef2f5"/>' +
        '<path d="M5 35L123 9M5 13L123 29" stroke="#b7c4cf"/>' +
        '<text x="64" y="30" font-size="23" font-family="monospace" text-anchor="middle" fill="#203040">' +
        code +
        '</text></svg>',
    )
  );
}

function demoChallenge(flowId: string, flow: DemoPasswordFlow) {
  const availableChannels = demoTwofaMethods.filter((item) => !flow.followup || item.channel === 'email');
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

export interface MiCloudAuthContext {
  accounts: MockAccount[];
  nextSeq: () => number;
  formatAccount: (acct: MockAccount) => MockAccount;
}

export class MiCloudBackupAuthHandler {
  private qrFlows = new Map<string, { polls: number; createdAt: number; reloginId?: string }>();
  readonly passwordFlows = new Map<string, DemoPasswordFlow>();

  reset(): void {
    this.qrFlows.clear();
    this.passwordFlows.clear();
  }

  handle(req: DemoRequestContext, ctx: MiCloudAuthContext): Response | null {
    const p = req.path;
    const m = req.method;

    if (m === 'POST' && p === '/api/accounts/login-qr/start') {
      const body = req.bodyJson<{ reloginAccountId?: string }>();
      const flowId = `demo_qr_${ctx.nextSeq()}`;
      this.qrFlows.set(flowId, { polls: 0, createdAt: Date.now(), reloginId: body.reloginAccountId });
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
      const flow = this.qrFlows.get(flowId);
      if (!flow) return errorResponse('扫码会话不存在', 404, { errorCode: 'QR_FLOW_NOT_FOUND' });
      flow.polls += 1;
      if (flow.polls === 1) return jsonResponse({ ok: true, flowId, status: 'waiting', error: null, account: null });
      if (flow.polls === 2) return jsonResponse({ ok: true, flowId, status: 'scanned', error: null, account: null });
      this.qrFlows.delete(flowId);
      const now = Math.floor(Date.now() / 1000);
      const existingIdx = flow.reloginId
        ? ctx.accounts.findIndex((a) => a.accountId === flow.reloginId)
        : -1;
      let savedAcct: MockAccount;
      if (existingIdx >= 0) {
        savedAcct = {
          ...ctx.accounts[existingIdx],
          status: 'ok',
          loginMethod: 'qr',
          lastCheckAt: now,
          lastError: '',
        };
        ctx.accounts[existingIdx] = savedAcct;
      } else {
        savedAcct = {
          accountId: flow.reloginId || `mi_demo_${ctx.nextSeq()}`,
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
        ctx.accounts.push(savedAcct);
      }
      return jsonResponse({ ok: true, flowId, status: 'completed', error: null, account: ctx.formatAccount(savedAcct) });
    }

    if (m === 'POST' && p === '/api/accounts/login-qr/cancel') {
      const body = req.bodyJson<{ flowId?: string }>();
      if (body.flowId) this.qrFlows.delete(body.flowId);
      return jsonResponse({ ok: true, cancelled: true });
    }

    if (m === 'POST' && p === '/api/accounts/login-password/captcha-refresh') {
      const body = req.bodyJson<{ flowId?: string }>();
      const flowId = String(body.flowId || '').trim();
      const flow = this.passwordFlows.get(flowId);
      if (!flow || flow.phase !== 'captcha' || Date.now() - flow.updatedAt > 600000) {
        this.passwordFlows.delete(flowId);
        return errorResponse('登录验证会话已失效，请重新登录', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
      }
      flow.code = `D${String(ctx.nextSeq()).padStart(3, '0')}`;
      flow.updatedAt = Date.now();
      return jsonResponse({ ok: true, flowId, captchaDataUrl: demoCaptchaImage(flow.code) });
    }

    if (m === 'POST' && p === '/api/accounts/login-password/cancel') {
      const body = req.bodyJson<{ flowId?: string }>();
      if (body.flowId) this.passwordFlows.delete(String(body.flowId).trim());
      return jsonResponse({ ok: true, cancelled: true });
    }

    if (m === 'POST' && p === '/api/accounts/login-password/twofa-select') {
      const body = req.bodyJson<{ flowId?: string; channel?: string }>();
      const flowId = String(body.flowId || '').trim();
      const channel = String(body.channel || '').trim() as 'device_push' | 'phone' | 'email';
      const flow = this.passwordFlows.get(flowId);
      if (!flow || flow.phase !== 'twofa' || Date.now() - flow.updatedAt > 600000) {
        this.passwordFlows.delete(flowId);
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
      const flow = this.passwordFlows.get(flowId);
      if (!flow || flow.phase !== 'twofa' || Date.now() - flow.updatedAt > 600000) {
        this.passwordFlows.delete(flowId);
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
      this.passwordFlows.delete(flowId);
      const savedAcct = this.upsertPasswordAccount(ctx, reloginId, 'password', '密码登录账号（演示）');
      return jsonResponse({
        ok: true,
        flowId,
        channel: 'device_push',
        status: 'completed',
        error: null,
        account: ctx.formatAccount(savedAcct),
      });
    }

    if (m === 'POST' && p === '/api/accounts/login-password/verify') {
      const body = req.bodyJson<{ flowId?: string; code?: string }>();
      const flowId = String(body.flowId || '').trim();
      const flow = this.passwordFlows.get(flowId);
      if (!flow || flow.phase !== 'twofa' || Date.now() - flow.updatedAt > 600000) {
        this.passwordFlows.delete(flowId);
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
      this.passwordFlows.delete(flowId);
      const savedAcct = this.upsertPasswordAccount(ctx, reloginId, 'password', '密码登录账号（演示）');
      return jsonResponse({ ok: true, status: 'completed', account: ctx.formatAccount(savedAcct) });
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
        for (const [fid, candidate] of this.passwordFlows) {
          if (Date.now() - candidate.updatedAt > 600000) this.passwordFlows.delete(fid);
        }
        const suppliedFlowId = String(body.flowId || '').trim();
        if (!suppliedFlowId) {
          // Demo always exposes the optional CAPTCHA UI; no actual credentials
          // are sent or saved and the password need not be a real password.
          const flowId = `demo_pw_${ctx.nextSeq()}`;
          const code = `D${String(ctx.nextSeq()).padStart(3, '0')}`;
          if (this.passwordFlows.size >= 32) {
            const oldest = this.passwordFlows.keys().next().value;
            if (oldest) this.passwordFlows.delete(oldest);
          }
          this.passwordFlows.set(flowId, { account, code, updatedAt: Date.now(), reloginId, phase: 'captcha' });
          return jsonResponse({ ok: true, status: 'captcha_required', flowId, captchaDataUrl: demoCaptchaImage(code) });
        }
        const flow = this.passwordFlows.get(suppliedFlowId);
        if (!flow || flow.phase !== 'captcha' || flow.account !== account || flow.reloginId !== reloginId) {
          return errorResponse('登录验证会话已失效，请重新登录', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
        }
        if (String(body.captchaCode || '').trim() !== flow.code) {
          flow.code = `D${String(ctx.nextSeq()).padStart(3, '0')}`;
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
        this.passwordFlows.delete(suppliedFlowId);
      }
      const savedAcct = this.upsertPasswordAccount(
        ctx,
        reloginId,
        loginMethod,
        p.includes('import') ? '导入账号（演示）' : '密码登录账号（演示）',
      );
      return jsonResponse({ ok: true, status: 'completed', account: ctx.formatAccount(savedAcct) });
    }

    if (m === 'POST' && p === '/api/accounts/e2ee/push') {
      return jsonResponse({ ok: true, pushed: true });
    }

    if (m === 'POST' && p === '/api/accounts/e2ee/unlock') {
      const body = req.bodyJson<{ accountId?: string; code?: string }>();
      if (!/^\d{6}$/.test(String(body.code || '').trim())) {
        return errorResponse('请输入 6 位纯数字验证码', 400, { errorCode: 'E2EE_INVALID_CODE' });
      }
      const acct = ctx.accounts.find((a) => a.accountId === body.accountId);
      if (!acct) return errorResponse('账号不存在', 404, { errorCode: 'ACCOUNT_NOT_FOUND' });
      acct.e2eeUnlocked = true;
      acct.localMaxAppKeyVersion = acct.maxAppKeyVersion;
      return jsonResponse({ ok: true, account: ctx.formatAccount(acct) });
    }

    return null;
  }

  private upsertPasswordAccount(
    ctx: MiCloudAuthContext,
    reloginId: string | undefined,
    loginMethod: string,
    nickname: string,
  ): MockAccount {
    const now = Math.floor(Date.now() / 1000);
    const existingIdx = reloginId ? ctx.accounts.findIndex((a) => a.accountId === reloginId) : -1;
    if (existingIdx >= 0) {
      const savedAcct: MockAccount = {
        ...ctx.accounts[existingIdx],
        status: 'ok',
        loginMethod,
        lastCheckAt: now,
        lastError: '',
      };
      ctx.accounts[existingIdx] = savedAcct;
      return savedAcct;
    }
    const savedAcct: MockAccount = {
      accountId: `mi_demo_${ctx.nextSeq()}`,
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
    ctx.accounts.push(savedAcct);
    return savedAcct;
  }
}
