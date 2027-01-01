export type AlertChannelKind =
  | 'bark'
  | 'dingtalk'
  | 'feishu'
  | 'wecom'
  | 'telegram'
  | 'webhook'
  | 'smtp';

export type AlertStatusKey = 'failed' | 'interrupted' | 'succeeded';

export type AlertSmtpSecurity = 'starttls' | 'ssl';

export interface AlertChannelPublic {
  id: string;
  name: string;
  kind: AlertChannelKind;
  enabled: boolean;
  createdAtMs: number;
  updatedAtMs: number;
  lastDeliveryStatus: 'never' | 'succeeded' | 'failed';
  lastDeliveryAtMs: number | null;
  lastDeliveryError: string | null;
  lastDeliveryKind: 'alert' | 'test' | null;
  maskedUrl?: string;
  hasUrl?: boolean;
  hasSecret?: boolean;
  group?: string;
  customHeaderName?: string;
  hasCustomHeaderValue?: boolean;
  chatId?: string;
  apiBaseUrl?: string;
  hasBotToken?: boolean;
  host?: string;
  port?: number;
  security?: AlertSmtpSecurity;
  username?: string;
  hasPassword?: boolean;
  fromAddress?: string;
  toAddresses?: string[];
}

export interface AlertRoutingRule {
  id: string;
  name: string;
  enabled: boolean;
  statuses: AlertStatusKey[];
  sources: string[];
  channelIds: string[];
  createdAtMs: number;
  updatedAtMs: number;
}

export interface AlertSourceOption {
  id: string;
  label: string;
}

export interface AlertSettingsPayload {
  channels: AlertChannelPublic[];
  rules: AlertRoutingRule[];
  availableSources: AlertSourceOption[];
}

export interface AlertTestResult {
  ok: boolean;
  message?: string;
  error?: string;
  errorCode?: string;
  deliveredAtMs?: number;
  channel?: AlertChannelPublic | null;
}

export interface AlertChannelDraft {
  id?: string;
  name: string;
  kind: AlertChannelKind;
  enabled: boolean;
  url: string;
  secret: string;
  group: string;
  customHeaderName: string;
  customHeaderValue: string;
  botToken: string;
  chatId: string;
  apiBaseUrl: string;
  host: string;
  port: string;
  security: AlertSmtpSecurity;
  username: string;
  password: string;
  fromAddress: string;
  toAddresses: string;
}

export interface AlertRuleDraft {
  id?: string;
  name: string;
  enabled: boolean;
  statuses: AlertStatusKey[];
  sources: string[];
  channelIds: string[];
}

export interface AlertChannelPresetMeta {
  kind: AlertChannelKind;
  label: string;
  shortLabel: string;
  urlPlaceholder?: string;
  secretLabel?: string;
  secretHint?: string;
}

export const ALERT_CHANNEL_PRESETS: AlertChannelPresetMeta[] = [
  {
    kind: 'bark',
    label: 'Bark 推送',
    shortLabel: 'Bark',
    urlPlaceholder: 'https://api.day.app/<device_key>',
  },
  {
    kind: 'dingtalk',
    label: '钉钉机器人',
    shortLabel: '钉钉',
    urlPlaceholder: 'https://oapi.dingtalk.com/robot/send?access_token=...',
    secretLabel: '加签密钥（可选）',
    secretHint: '以 SEC 开头的钉钉机器人加签密钥',
  },
  {
    kind: 'feishu',
    label: '飞书机器人',
    shortLabel: '飞书',
    urlPlaceholder: 'https://open.feishu.cn/open-apis/bot/v2/hook/...',
    secretLabel: '签名校验密钥（可选）',
    secretHint: '飞书自定义机器人开启签名校验时的密钥',
  },
  {
    kind: 'wecom',
    label: '企业微信机器人',
    shortLabel: '企业微信',
    urlPlaceholder: 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...',
  },
  {
    kind: 'telegram',
    label: 'Telegram Bot',
    shortLabel: 'Telegram',
  },
  {
    kind: 'webhook',
    label: '自定义 JSON Webhook',
    shortLabel: 'Webhook',
    urlPlaceholder: 'https://example.com/hooks/nas-alerts',
    secretLabel: 'HMAC 签名密钥（可选）',
    secretHint: '通过 X-Hub-Signature-256 请求头签名',
  },
  {
    kind: 'smtp',
    label: 'SMTP 邮件',
    shortLabel: 'SMTP',
  },
];

export const ALERT_STATUS_OPTIONS: Array<{
  key: AlertStatusKey;
  label: string;
  pillClass: string;
}> = [
  { key: 'failed', label: '失败', pillClass: 'hg-pill-danger' },
  { key: 'interrupted', label: '重启中断', pillClass: 'hg-pill-warn' },
  { key: 'succeeded', label: '已完成', pillClass: 'hg-pill-ok' },
];

export function getChannelPresetMeta(kind: AlertChannelKind): AlertChannelPresetMeta {
  return ALERT_CHANNEL_PRESETS.find((item) => item.kind === kind) ?? ALERT_CHANNEL_PRESETS[5];
}

export function createEmptyChannelDraft(kind: AlertChannelKind = 'bark'): AlertChannelDraft {
  return {
    name: '',
    kind,
    enabled: true,
    url: '',
    secret: '',
    group: 'Xiaomi NAS Hub',
    customHeaderName: '',
    customHeaderValue: '',
    botToken: '',
    chatId: '',
    apiBaseUrl: 'https://api.telegram.org',
    host: '',
    port: '587',
    security: 'starttls',
    username: '',
    password: '',
    fromAddress: '',
    toAddresses: '',
  };
}

export function channelToDraft(channel: AlertChannelPublic): AlertChannelDraft {
  return {
    id: channel.id,
    name: channel.name,
    kind: channel.kind,
    enabled: channel.enabled,
    url: '',
    secret: '',
    group: channel.group ?? '',
    customHeaderName: channel.customHeaderName ?? '',
    customHeaderValue: '',
    botToken: '',
    chatId: channel.chatId ?? '',
    apiBaseUrl: channel.apiBaseUrl ?? 'https://api.telegram.org',
    host: channel.host ?? '',
    port: String(channel.port ?? (channel.security === 'ssl' ? 465 : 587)),
    security: channel.security ?? 'starttls',
    username: channel.username ?? '',
    password: '',
    fromAddress: channel.fromAddress ?? '',
    toAddresses: (channel.toAddresses ?? []).join(', '),
  };
}

export function buildChannelSavePayload(draft: AlertChannelDraft): Record<string, unknown> {
  const base: Record<string, unknown> = {
    name: draft.name.trim(),
    kind: draft.kind,
    enabled: draft.enabled,
  };
  if (draft.id) {
    base.id = draft.id;
  }
  if (draft.kind === 'smtp') {
    const parsedPort = Number.parseInt(draft.port.trim(), 10);
    base.host = draft.host.trim();
    base.port = Number.isFinite(parsedPort) ? parsedPort : draft.security === 'ssl' ? 465 : 587;
    base.security = draft.security;
    base.username = draft.username.trim();
    if (draft.password.trim()) {
      base.password = draft.password.trim();
    }
    base.fromAddress = draft.fromAddress.trim();
    base.toAddresses = draft.toAddresses
      .split(/[,;]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    return base;
  }
  if (draft.kind === 'telegram') {
    if (draft.botToken.trim()) {
      base.botToken = draft.botToken.trim();
    }
    base.chatId = draft.chatId.trim();
    base.apiBaseUrl = draft.apiBaseUrl.trim() || 'https://api.telegram.org';
    return base;
  }
  if (draft.url.trim()) {
    base.url = draft.url.trim();
  }
  if (draft.kind === 'bark') {
    base.group = draft.group.trim();
  }
  if (draft.kind === 'dingtalk' || draft.kind === 'feishu' || draft.kind === 'webhook') {
    if (draft.secret.trim()) {
      base.secret = draft.secret.trim();
    }
  }
  if (draft.kind === 'webhook') {
    base.customHeaderName = draft.customHeaderName.trim();
    if (draft.customHeaderValue.trim()) {
      base.customHeaderValue = draft.customHeaderValue.trim();
    }
  }
  return base;
}

export function createEmptyRuleDraft(defaultChannelIds: string[] = []): AlertRuleDraft {
  return {
    name: '',
    enabled: true,
    statuses: ['failed', 'interrupted'],
    sources: ['all'],
    channelIds: defaultChannelIds.slice(0, 1),
  };
}

export function ruleToDraft(rule: AlertRoutingRule): AlertRuleDraft {
  return {
    id: rule.id,
    name: rule.name,
    enabled: rule.enabled,
    statuses: [...rule.statuses],
    sources: [...rule.sources],
    channelIds: [...rule.channelIds],
  };
}

export function formatChannelTargetSummary(channel: AlertChannelPublic): string {
  if (channel.kind === 'smtp') {
    const sec = (channel.security ?? 'starttls').toUpperCase();
    const toCount = channel.toAddresses?.length ?? 0;
    return `${channel.host ?? ''}:${channel.port ?? 587} (${sec}) · ${toCount} 个收件人`;
  }
  if (channel.kind === 'telegram') {
    return `Chat ID: ${channel.chatId ?? ''}`;
  }
  return channel.maskedUrl || '已配置 Webhook';
}

export function formatAlertTimestamp(tsMs: number | null | undefined): string {
  if (!tsMs || !Number.isFinite(tsMs) || tsMs <= 0) {
    return '尚未发送';
  }
  try {
    const date = new Date(tsMs);
    const pad = (n: number) => String(n).padStart(2, '0');
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
  } catch {
    return '刚刚';
  }
}
