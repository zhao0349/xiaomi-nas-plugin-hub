import { errorResponse, okResponse, type DemoRouteMap } from './types';

const TWOFA_CHANNELS = [
  { channel: 'device_push', label: '小米设备推送', devices: ['小米手机（演示）'] },
  { channel: 'phone', label: '手机短信', maskedTarget: '***0000' },
  { channel: 'email', label: '邮箱', maskedTarget: 'd***@example.invalid' },
] as const;

export interface PasswordFlow {
  account: string;
  reloginAccountId?: string;
  code: string;
  updatedAt: number;
  cooldowns?: Partial<Record<'phone' | 'email', number>>;
  sent?: (typeof TWOFA_CHANNELS)[number]['channel'];
  pushPending?: boolean;
  followup?: boolean;
}

function loginFlowNotFound() {
  return errorResponse('登录验证会话已失效，请重新登录', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
}

// The code shown in the demo is local to this dialog and changes on every refresh or retry.
function nextCaptcha(flowId: string, flow: PasswordFlow) {
  flow.code = String(Number(flow.code) + 1);
  const captchaDataUrl = 'data:image/svg+xml;base64,' + btoa(
    '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="44" viewBox="0 0 128 44">' +
      '<rect width="128" height="44" rx="6" fill="#eef2f5"/>' +
      `<text x="64" y="30" font-size="22" font-family="monospace" text-anchor="middle" fill="#203040">${flow.code}</text>` +
      '</svg>',
  );
  return okResponse({ status: 'captcha_required', flowId, captchaDataUrl });
}

function twofaChannels(flow: PasswordFlow) {
  return TWOFA_CHANNELS.filter((c) => !flow.followup || c.channel === 'email');
}

function twofaChallenge(flowId: string, flow: PasswordFlow) {
  const availableChannels = twofaChannels(flow);
  const selected = availableChannels.find((c) => c.channel === flow.sent) ?? availableChannels[0];
  const until = flow.sent && flow.sent !== 'device_push' ? flow.cooldowns?.[flow.sent] : 0;
  return {
    status: 'twofa_required', flowId, ...selected, availableChannels, challengeSent: !!flow.sent,
    resendCooldownSec: until ? Math.max(0, Math.ceil((until - Date.now()) / 1000)) : 0,
  };
}

function pendingTwofaStatus(flowId: string, flow: PasswordFlow) {
  const challenge = twofaChallenge(flowId, flow);
  return okResponse({ flowId, channel: challenge.channel, status: challenge.status, challenge, error: null, account: null });
}

// Both workbenches use the same Xiaomi login dialog. Keep each plugin's flows and accounts separate.
export function createPasswordRoutes(
  base: '/api/accounts/login-password' | '/api/auth/password',
  flows: Map<string, PasswordFlow>,
  saveAccount: (reloginAccountId?: string) => unknown,
): DemoRouteMap {
  let seq = 0;

  function passwordFlow(id: string): PasswordFlow | undefined {
    const flow = flows.get(id);
    if (!flow) return;
    const now = Date.now();
    if (now - flow.updatedAt > 600_000) {
      flows.delete(id);
      return;
    }
    flow.updatedAt = now;
    return flow;
  }

  function finishPassword(flowId: string, flow: PasswordFlow): Response {
    const channel = flow.sent;
    if (!flow.followup && flow.account.toLowerCase().includes('2fa-chain')) {
      flow.followup = true;
      flow.cooldowns = {};
      flow.sent = undefined;
      return channel === 'device_push' ? pendingTwofaStatus(flowId, flow) : okResponse(twofaChallenge(flowId, flow));
    }
    flows.delete(flowId);
    return okResponse({ flowId, channel, status: 'completed', error: null, account: saveAccount(flow.reloginAccountId) });
  }

  return {
    [`POST ${base}/start`]: (req) => {
      const body = req.bodyJson<{ account?: string; password?: string; reloginAccountId?: string; flowId?: string; captchaCode?: string }>();
      const account = String(body.account || '').trim();
      if (!account || !body.password) return errorResponse('请输入小米账号和密码', 400, { errorCode: 'LOGIN_INVALID_INPUT' });
      if (!body.flowId) {
        const flowId = `pwd_demo_${++seq}`;
        const captcha = base === '/api/accounts/login-password' || account.toLowerCase().includes('captcha');
        const flow = { account, reloginAccountId: body.reloginAccountId, code: captcha ? '1000' : '', updatedAt: Date.now() };
        flows.set(flowId, flow);
        return captcha ? nextCaptcha(flowId, flow) : okResponse(twofaChallenge(flowId, flow));
      }
      const flow = passwordFlow(body.flowId);
      if (!flow?.code || flow.account !== account || flow.reloginAccountId !== body.reloginAccountId) return loginFlowNotFound();
      if (body.captchaCode !== flow.code) return nextCaptcha(body.flowId, flow);
      flow.code = '';
      if (base === '/api/auth/password' || account.toLowerCase().includes('2fa')) return okResponse(twofaChallenge(body.flowId, flow));
      return finishPassword(body.flowId, flow);
    },

    [`POST ${base}/captcha-refresh`]: (req) => {
      const { flowId } = req.bodyJson<{ flowId: string }>();
      const flow = passwordFlow(flowId);
      return flow?.code ? nextCaptcha(flowId, flow) : loginFlowNotFound();
    },

    [`POST ${base}/twofa-select`]: (req) => {
      const { flowId, channel } = req.bodyJson<{ flowId: string; channel: string }>();
      const flow = passwordFlow(flowId);
      if (!flow || flow.code) return loginFlowNotFound();
      const selected = twofaChannels(flow).find((c) => c.channel === channel);
      if (!selected) return errorResponse('所选验证方式不可用', 400, { errorCode: 'LOGIN_INVALID_INPUT' });
      if (selected.channel !== 'device_push') {
        flow.cooldowns ??= {};
        if ((flow.cooldowns[selected.channel] ?? 0) > flow.updatedAt) {
          // A refused switch leaves the previously sent code usable.
          if (flow.sent === channel) return okResponse(twofaChallenge(flowId, flow));
          const sendError = '发送过于频繁，请稍后重试';
          if (flow.sent && flow.sent !== 'device_push') return okResponse({ ...twofaChallenge(flowId, flow), sendError });
          flow.sent = undefined;
          flow.pushPending = false;
          return errorResponse(sendError, 429, { errorCode: 'LOGIN_2FA_SEND_FAILED' });
        }
        flow.cooldowns[selected.channel] = flow.updatedAt + 30_000;
      }
      flow.sent = selected.channel;
      flow.pushPending = channel === 'device_push';
      return okResponse(twofaChallenge(flowId, flow));
    },

    [`GET ${base}/twofa-status`]: (req) => {
      const flowId = req.searchParams.get('flowId') || '';
      const flow = passwordFlow(flowId);
      if (!flow || flow.code) return loginFlowNotFound();
      if (flow.followup && !flow.sent) return pendingTwofaStatus(flowId, flow);
      const channel = flow.sent ?? 'device_push';
      if (flow.sent === 'device_push' && !flow.pushPending) return finishPassword(flowId, flow);
      const status = flow.pushPending ? 'waiting' : 'idle';
      flow.pushPending = false;
      return okResponse({ flowId, channel, status, error: null, account: null });
    },

    [`POST ${base}/verify`]: (req) => {
      const { flowId, code } = req.bodyJson<{ flowId: string; code: string }>();
      const flow = passwordFlow(flowId);
      if (!flow || flow.code) return loginFlowNotFound();
      if (!flow.sent || flow.sent === 'device_push') return errorResponse('请先发送验证码', 400, { errorCode: 'LOGIN_INVALID_INPUT' });
      if (code !== '123456') return errorResponse('二次验证码错误，演示验证码为 123456', 400, { errorCode: 'LOGIN_2FA_WRONG' });
      return finishPassword(flowId, flow);
    },

    [`POST ${base}/cancel`]: (req) => {
      flows.delete(req.bodyJson<{ flowId: string }>().flowId);
      return okResponse({ cancelled: true });
    },
  };
}
