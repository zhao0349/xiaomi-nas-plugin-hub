import assert from 'node:assert/strict';
import test from 'node:test';
import {
  buildChannelSavePayload,
  channelToDraft,
  createEmptyChannelDraft,
  formatAlertTimestamp,
  formatChannelTargetSummary,
  type AlertChannelPublic,
} from './notificationAlerts';

test('buildChannelSavePayload builds SMTP payload and omits blank password on edit', () => {
  const existing: AlertChannelPublic = {
    id: 'ch_smtp_1',
    name: 'Admin Mail',
    kind: 'smtp',
    enabled: true,
    createdAtMs: 1000,
    updatedAtMs: 1000,
    lastDeliveryStatus: 'succeeded',
    lastDeliveryAtMs: 2000,
    lastDeliveryError: null,
    lastDeliveryKind: 'test',
    host: 'smtp.example.com',
    port: 465,
    security: 'ssl',
    username: 'nas@example.com',
    hasPassword: true,
    fromAddress: 'nas@example.com',
    toAddresses: ['a@example.com', 'b@example.com'],
  };

  const draft = channelToDraft(existing);
  assert.equal(draft.password, '');
  assert.equal(draft.port, '465');

  const payload = buildChannelSavePayload(draft);
  assert.equal(payload.id, 'ch_smtp_1');
  assert.equal(payload.port, 465);
  assert.equal('password' in payload, false);
  assert.deepEqual(payload.toAddresses, ['a@example.com', 'b@example.com']);
  assert.equal(
    formatChannelTargetSummary(existing),
    'smtp.example.com:465 (SSL) · 2 个收件人',
  );
});

test('buildChannelSavePayload builds webhook and telegram drafts cleanly', () => {
  const barkDraft = createEmptyChannelDraft('bark');
  barkDraft.name = 'Phone Bark';
  barkDraft.url = 'https://api.day.app/demo_key';
  const barkPayload = buildChannelSavePayload(barkDraft);
  assert.equal(barkPayload.kind, 'bark');
  assert.equal(barkPayload.url, 'https://api.day.app/demo_key');
  assert.equal(barkPayload.group, 'Xiaomi NAS Hub');

  const tgDraft = createEmptyChannelDraft('telegram');
  tgDraft.name = 'Ops TG';
  tgDraft.botToken = '1234:AA_token';
  tgDraft.chatId = '-100999';
  const tgPayload = buildChannelSavePayload(tgDraft);
  assert.equal(tgPayload.botToken, '1234:AA_token');
  assert.equal(tgPayload.chatId, '-100999');
  assert.equal(tgPayload.apiBaseUrl, 'https://api.telegram.org');

  assert.equal(formatAlertTimestamp(null), '尚未发送');
  assert.match(formatAlertTimestamp(1_700_000_000_000), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/);
});
