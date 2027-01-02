import React, { useCallback, useEffect, useId, useMemo, useState } from 'react';
import {
  ALERT_CHANNEL_PRESETS,
  ALERT_STATUS_OPTIONS,
  buildChannelSavePayload,
  channelToDraft,
  createEmptyChannelDraft,
  createEmptyRuleDraft,
  formatAlertTimestamp,
  formatChannelTargetSummary,
  getChannelPresetMeta,
  ruleToDraft,
  type AlertChannelDraft,
  type AlertChannelKind,
  type AlertChannelPublic,
  type AlertRoutingRule,
  type AlertRuleDraft,
  type AlertSmtpSecurity,
  type AlertSourceOption,
  type AlertStatusKey,
  type AlertTestResult,
} from '../lib/notificationAlerts';
import { AdaptivePicker } from './AdaptivePicker';
import { HyperGlassCheckbox } from './HyperGlassCheckbox';
import { HyperGlassIcon } from './HyperGlassIcon';
import { HyperGlassModal } from './HyperGlassModal';
import { HyperGlassNumberInput } from './HyperGlassNumberInput';
import {
  SegmentedControl,
  segmentedPanelId,
  segmentedTabId,
} from './SegmentedControl';

export interface NotificationSettingsModalProps {
  isOpen: boolean;
  triggerElementId?: string;
  apiUrl: (relPath: string) => string;
  buildHeaders: (includeJson: boolean, includeCsrf: boolean) => Record<string, string>;
  onAuthExpired?: (message: string) => void;
  onClose: () => void;
}

export const NotificationSettingsModal: React.FC<NotificationSettingsModalProps> = ({
  isOpen,
  triggerElementId,
  apiUrl,
  buildHeaders,
  onAuthExpired,
  onClose,
}) => {
  const controlId = `hg-notif-settings-${useId()}`;
  const [activeTab, setActiveTab] = useState<'channels' | 'rules'>('channels');
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [testingChannelId, setTestingChannelId] = useState<string | null>(null);
  const [channels, setChannels] = useState<AlertChannelPublic[]>([]);
  const [rules, setRules] = useState<AlertRoutingRule[]>([]);
  const [availableSources, setAvailableSources] = useState<AlertSourceOption[]>([
    { id: 'all', label: '全部来源' },
    { id: 'hub', label: '插件中心' },
  ]);
  const [banner, setBanner] = useState<{ tone: 'ok' | 'error'; text: string } | null>(null);

  const [channelFormOpen, setChannelFormOpen] = useState(false);
  const [editingChannel, setEditingChannel] = useState<AlertChannelPublic | null>(null);
  const [channelDraft, setChannelDraft] = useState<AlertChannelDraft>(() =>
    createEmptyChannelDraft('bark'),
  );

  const [ruleFormOpen, setRuleFormOpen] = useState(false);
  const [ruleDraft, setRuleDraft] = useState<AlertRuleDraft>(() => createEmptyRuleDraft());

  const fetchSettings = useCallback(async () => {
    setLoading(true);
    setBanner(null);
    try {
      const resp = await fetch(apiUrl('api/notifications/settings'), {
        method: 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        headers: buildHeaders(false, false),
      });
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      if (resp.status === 401) {
        onAuthExpired?.(typeof body?.error === 'string' ? body.error : '登录会话已失效');
        return;
      }
      if (!resp.ok || !body?.ok) {
        setBanner({
          tone: 'error',
          text: typeof body?.error === 'string' ? body.error : '加载通知设置失败',
        });
        return;
      }
      setChannels(Array.isArray(body.channels) ? (body.channels as AlertChannelPublic[]) : []);
      setRules(Array.isArray(body.rules) ? (body.rules as AlertRoutingRule[]) : []);
      if (Array.isArray(body.availableSources) && body.availableSources.length > 0) {
        setAvailableSources(body.availableSources as AlertSourceOption[]);
      }
    } catch {
      setBanner({ tone: 'error', text: '无法连接到插件中心服务' });
    } finally {
      setLoading(false);
    }
  }, [apiUrl, buildHeaders, onAuthExpired]);

  useEffect(() => {
    if (!isOpen) {
      return;
    }
    setChannelFormOpen(false);
    setEditingChannel(null);
    setRuleFormOpen(false);
    void fetchSettings();
  }, [isOpen, fetchSettings]);

  const postAction = useCallback(
    async (
      relPath: string,
      payload: Record<string, unknown>,
    ): Promise<Record<string, unknown> | null> => {
      const resp = await fetch(apiUrl(relPath), {
        method: 'POST',
        credentials: 'same-origin',
        cache: 'no-store',
        headers: buildHeaders(true, true),
        body: JSON.stringify(payload),
      });
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      if (resp.status === 401) {
        onAuthExpired?.(typeof body?.error === 'string' ? body.error : '登录会话已失效');
        return null;
      }
      if (!resp.ok || !body?.ok) {
        throw new Error(typeof body?.error === 'string' ? body.error : '操作失败');
      }
      return body;
    },
    [apiUrl, buildHeaders, onAuthExpired],
  );

  const channelMap = useMemo(() => {
    const map = new Map<string, AlertChannelPublic>();
    for (const ch of channels) {
      map.set(ch.id, ch);
    }
    return map;
  }, [channels]);

  const sourceLabelMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const src of availableSources) {
      map.set(src.id, src.label);
    }
    return map;
  }, [availableSources]);

  const handleOpenCreateChannel = () => {
    setBanner(null);
    setEditingChannel(null);
    setChannelDraft(createEmptyChannelDraft('bark'));
    setChannelFormOpen(true);
  };

  const handleOpenEditChannel = (ch: AlertChannelPublic) => {
    setBanner(null);
    setEditingChannel(ch);
    setChannelDraft(channelToDraft(ch));
    setChannelFormOpen(true);
  };

  const handleSaveChannel = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setBanner(null);
    try {
      const payload = buildChannelSavePayload(channelDraft);
      const endpoint = channelDraft.id
        ? 'api/notifications/channels/update'
        : 'api/notifications/channels/create';
      const body = await postAction(endpoint, payload);
      if (!body) return;
      if (Array.isArray(body.channels)) {
        setChannels(body.channels as AlertChannelPublic[]);
      }
      if (Array.isArray(body.rules)) {
        setRules(body.rules as AlertRoutingRule[]);
      }
      setChannelFormOpen(false);
      setEditingChannel(null);
      setBanner({
        tone: 'ok',
        text: channelDraft.id ? '推送通道已更新' : '推送通道已创建',
      });
    } catch (err) {
      setBanner({
        tone: 'error',
        text: err instanceof Error ? err.message : '保存通道失败',
      });
    } finally {
      setBusy(false);
    }
  };

  const handleToggleChannel = async (ch: AlertChannelPublic) => {
    setBusy(true);
    setBanner(null);
    try {
      const payload = buildChannelSavePayload({
        ...channelToDraft(ch),
        enabled: !ch.enabled,
      });
      const body = await postAction('api/notifications/channels/update', payload);
      if (!body) return;
      if (Array.isArray(body.channels)) {
        setChannels(body.channels as AlertChannelPublic[]);
      }
      if (Array.isArray(body.rules)) {
        setRules(body.rules as AlertRoutingRule[]);
      }
    } catch (err) {
      setBanner({
        tone: 'error',
        text: err instanceof Error ? err.message : '更新通道状态失败',
      });
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteChannel = async (ch: AlertChannelPublic) => {
    setBusy(true);
    setBanner(null);
    try {
      const body = await postAction('api/notifications/channels/delete', { id: ch.id });
      if (!body) return;
      if (Array.isArray(body.channels)) {
        setChannels(body.channels as AlertChannelPublic[]);
      }
      if (Array.isArray(body.rules)) {
        setRules(body.rules as AlertRoutingRule[]);
      }
      if (editingChannel?.id === ch.id) {
        setChannelFormOpen(false);
        setEditingChannel(null);
      }
      setBanner({ tone: 'ok', text: `已删除推送通道「${ch.name}」` });
    } catch (err) {
      setBanner({
        tone: 'error',
        text: err instanceof Error ? err.message : '删除通道失败',
      });
    } finally {
      setBusy(false);
    }
  };

  const handleTestChannel = async (ch: AlertChannelPublic) => {
    setTestingChannelId(ch.id);
    setBanner(null);
    try {
      const body = await postAction('api/notifications/channels/test', { channelId: ch.id });
      if (!body) return;
      if (Array.isArray(body.channels)) {
        setChannels(body.channels as AlertChannelPublic[]);
      }
      const res = body.result as AlertTestResult | undefined;
      if (res?.ok) {
        setBanner({
          tone: 'ok',
          text: `通道「${ch.name}」测试告警发送成功`,
        });
      } else {
        setBanner({
          tone: 'error',
          text: `通道「${ch.name}」测试发送失败：${res?.error || '未知错误'}`,
        });
      }
    } catch (err) {
      setBanner({
        tone: 'error',
        text: err instanceof Error ? err.message : '测试发送失败',
      });
    } finally {
      setTestingChannelId(null);
    }
  };

  const handleOpenCreateRule = () => {
    setBanner(null);
    const defaultIds = channels.filter((c) => c.enabled).map((c) => c.id);
    setRuleDraft(createEmptyRuleDraft(defaultIds.length > 0 ? defaultIds : channels.map((c) => c.id)));
    setRuleFormOpen(true);
  };

  const handleOpenEditRule = (rule: AlertRoutingRule) => {
    setBanner(null);
    setRuleDraft(ruleToDraft(rule));
    setRuleFormOpen(true);
  };

  const handleSaveRule = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setBanner(null);
    try {
      const payload: Record<string, unknown> = {
        name: ruleDraft.name.trim(),
        enabled: ruleDraft.enabled,
        statuses: ruleDraft.statuses,
        sources: ruleDraft.sources,
        channelIds: ruleDraft.channelIds,
      };
      if (ruleDraft.id) {
        payload.id = ruleDraft.id;
      }
      const endpoint = ruleDraft.id
        ? 'api/notifications/rules/update'
        : 'api/notifications/rules/create';
      const body = await postAction(endpoint, payload);
      if (!body) return;
      if (Array.isArray(body.rules)) {
        setRules(body.rules as AlertRoutingRule[]);
      }
      setRuleFormOpen(false);
      setBanner({
        tone: 'ok',
        text: ruleDraft.id ? '路由规则已更新' : '路由规则已创建',
      });
    } catch (err) {
      setBanner({
        tone: 'error',
        text: err instanceof Error ? err.message : '保存路由规则失败',
      });
    } finally {
      setBusy(false);
    }
  };

  const handleToggleRule = async (rule: AlertRoutingRule) => {
    setBusy(true);
    setBanner(null);
    try {
      const body = await postAction('api/notifications/rules/update', {
        id: rule.id,
        name: rule.name,
        enabled: !rule.enabled,
        statuses: rule.statuses,
        sources: rule.sources,
        channelIds: rule.channelIds,
      });
      if (!body) return;
      if (Array.isArray(body.rules)) {
        setRules(body.rules as AlertRoutingRule[]);
      }
    } catch (err) {
      setBanner({
        tone: 'error',
        text: err instanceof Error ? err.message : '更新规则状态失败',
      });
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteRule = async (rule: AlertRoutingRule) => {
    setBusy(true);
    setBanner(null);
    try {
      const body = await postAction('api/notifications/rules/delete', { id: rule.id });
      if (!body) return;
      if (Array.isArray(body.rules)) {
        setRules(body.rules as AlertRoutingRule[]);
      }
      setBanner({ tone: 'ok', text: `已删除路由规则「${rule.name}」` });
    } catch (err) {
      setBanner({
        tone: 'error',
        text: err instanceof Error ? err.message : '删除规则失败',
      });
    } finally {
      setBusy(false);
    }
  };

  const toggleRuleStatus = (status: AlertStatusKey) => {
    setRuleDraft((prev) => {
      const exists = prev.statuses.includes(status);
      const next = exists
        ? prev.statuses.filter((s) => s !== status)
        : [...prev.statuses, status];
      return { ...prev, statuses: next };
    });
  };

  const toggleRuleSource = (sourceId: string) => {
    setRuleDraft((prev) => {
      if (sourceId === 'all') {
        return { ...prev, sources: ['all'] };
      }
      const withoutAll = prev.sources.filter((s) => s !== 'all');
      const exists = withoutAll.includes(sourceId);
      const next = exists
        ? withoutAll.filter((s) => s !== sourceId)
        : [...withoutAll, sourceId];
      return { ...prev, sources: next.length > 0 ? next : ['all'] };
    });
  };

  const toggleRuleChannel = (channelId: string) => {
    setRuleDraft((prev) => {
      const exists = prev.channelIds.includes(channelId);
      const next = exists
        ? prev.channelIds.filter((c) => c !== channelId)
        : [...prev.channelIds, channelId];
      return { ...prev, channelIds: next };
    });
  };

  const activePreset = getChannelPresetMeta(channelDraft.kind);

  return (
    <HyperGlassModal
      isOpen={isOpen}
      modalId="notification-settings-modal"
      title="外部告警与路由设置"
      subtitle="配置 Webhook 或 SMTP 邮件通道，并按状态与来源自动推送失败与完成告警"
      size="wide"
      triggerElementId={triggerElementId}
      dialogTestId="hg-notification-settings-modal"
      closeDisabled={busy}
      onClose={onClose}
      footer={({ onRequestClose }) => (
        <button
          type="button"
          className="hg-btn hg-btn-glass"
          onClick={onRequestClose}
          disabled={busy}
        >
          关闭
        </button>
      )}
    >
      <div className="hg-ns-toolbar">
        <SegmentedControl
          idPrefix={controlId}
          ariaLabel="通知设置视图切换"
          value={activeTab}
          onChange={(next) => {
            setActiveTab(next as 'channels' | 'rules');
            setBanner(null);
          }}
          options={[
            { id: 'channels', label: '推送通道', count: channels.length, testId: 'hg-ns-tab-channels' },
            { id: 'rules', label: '路由规则', count: rules.length, testId: 'hg-ns-tab-rules' },
          ]}
        />

        {activeTab === 'channels' ? (
          <button
            type="button"
            className="hg-btn hg-btn-primary hg-btn-sm"
            data-testid="hg-ns-add-channel-btn"
            disabled={busy}
            onClick={handleOpenCreateChannel}
          >
            <HyperGlassIcon name="plus" size={14} />
            <span>添加通道</span>
          </button>
        ) : (
          <button
            type="button"
            className="hg-btn hg-btn-primary hg-btn-sm"
            data-testid="hg-ns-add-rule-btn"
            disabled={busy || channels.length === 0}
            onClick={handleOpenCreateRule}
          >
            <HyperGlassIcon name="plus" size={14} />
            <span>添加规则</span>
          </button>
        )}
      </div>

      {banner ? (
        <div
          className={`hg-ns-banner ${banner.tone === 'ok' ? 'is-ok' : 'is-error'}`}
          role={banner.tone === 'error' ? 'alert' : 'status'}
          data-testid="hg-ns-banner"
        >
          <span>{banner.text}</span>
          <button
            type="button"
            className="hg-btn hg-btn-sm hg-btn-glass"
            aria-label="关闭提示"
            onClick={() => setBanner(null)}
          >
            ×
          </button>
        </div>
      ) : null}

      {loading ? (
        <div className="hg-ns-empty">
          <HyperGlassIcon name="spinner" size={18} className="hg-spin" /> 正在加载通知设置…
        </div>
      ) : activeTab === 'channels' ? (
        <div
          id={segmentedPanelId(controlId, 'channels')}
          role="tabpanel"
          aria-labelledby={segmentedTabId(controlId, 'channels')}
        >
          <p className="hg-ns-intro">
            凭据与 Webhook 令牌以 0600 私有权限保存在本地且不在诊断包中导出；所有外发请求默认拦截回环与内网地址。
          </p>

          {channelFormOpen ? (
            <form
              className="hg-ns-form"
              onSubmit={handleSaveChannel}
              data-testid="hg-ns-channel-form"
            >
              <h3 className="hg-ns-form-title">
                {editingChannel ? `编辑通道：${editingChannel.name}` : '新建推送通道'}
              </h3>

              <div className="hg-ns-form-grid">
                <div className="hg-ns-field">
                  <label className="hg-ns-label" htmlFor={`${controlId}-ch-name`}>
                    通道名称
                  </label>
                  <input
                    id={`${controlId}-ch-name`}
                    data-testid="hg-ns-ch-name"
                    className="hg-text-input"
                    type="text"
                    required
                    maxLength={64}
                    placeholder="例如：我的手机 Bark / 管理员邮箱"
                    value={channelDraft.name}
                    onChange={(e) =>
                      setChannelDraft((prev) => ({ ...prev, name: e.target.value }))
                    }
                  />
                </div>

                <div className="hg-ns-field">
                  <label className="hg-ns-label" htmlFor={`${controlId}-ch-kind`}>
                    通道类型
                  </label>
                  <AdaptivePicker<AlertChannelKind>
                    id={`${controlId}-ch-kind`}
                    testId="hg-ns-ch-kind"
                    sheetTitle="选择通道类型"
                    variant="wheel"
                    disabled={Boolean(editingChannel)}
                    value={channelDraft.kind}
                    options={ALERT_CHANNEL_PRESETS.map((preset) => ({
                      value: preset.kind,
                      label: preset.label,
                    }))}
                    onChange={(nextKind) => {
                      setChannelDraft((prev) => ({
                        ...createEmptyChannelDraft(nextKind),
                        name: prev.name,
                        enabled: prev.enabled,
                      }));
                    }}
                  />
                </div>

                {channelDraft.kind === 'smtp' ? (
                  <>
                    <div className="hg-ns-field">
                      <label className="hg-ns-label" htmlFor={`${controlId}-smtp-host`}>
                        SMTP 主机
                      </label>
                      <input
                        id={`${controlId}-smtp-host`}
                        data-testid="hg-ns-smtp-host"
                        className="hg-text-input"
                        type="text"
                        required
                        placeholder="smtp.example.com"
                        value={channelDraft.host}
                        onChange={(e) =>
                          setChannelDraft((prev) => ({ ...prev, host: e.target.value }))
                        }
                      />
                    </div>

                    <div className="hg-ns-field">
                      <label className="hg-ns-label" htmlFor={`${controlId}-smtp-security`}>
                        加密方式与端口
                      </label>
                      <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
                        <AdaptivePicker<AlertSmtpSecurity>
                          id={`${controlId}-smtp-security`}
                          sheetTitle="选择 SMTP 加密方式"
                          variant="wheel"
                          value={channelDraft.security}
                          options={[
                            { value: 'starttls', label: 'STARTTLS (587)' },
                            { value: 'ssl', label: 'SSL/TLS (465)' },
                          ]}
                          onChange={(sec) => {
                            setChannelDraft((prev) => ({
                              ...prev,
                              security: sec,
                              port: sec === 'ssl' ? '465' : '587',
                            }));
                          }}
                        />
                        <HyperGlassNumberInput
                          aria-label="SMTP 端口"
                          data-testid="hg-ns-smtp-port"
                          stepper={false}
                          min={1}
                          max={65535}
                          value={channelDraft.port}
                          onChange={(val) =>
                            setChannelDraft((prev) => ({ ...prev, port: val }))
                          }
                        />
                      </div>
                    </div>

                    <div className="hg-ns-field">
                      <label className="hg-ns-label" htmlFor={`${controlId}-smtp-user`}>
                        登录用户名
                      </label>
                      <input
                        id={`${controlId}-smtp-user`}
                        className="hg-text-input"
                        type="text"
                        placeholder="alerts@example.com"
                        value={channelDraft.username}
                        onChange={(e) =>
                          setChannelDraft((prev) => ({ ...prev, username: e.target.value }))
                        }
                      />
                    </div>

                    <div className="hg-ns-field">
                      <label className="hg-ns-label" htmlFor={`${controlId}-smtp-pass`}>
                        密码 / 授权码
                      </label>
                      <input
                        id={`${controlId}-smtp-pass`}
                        className="hg-text-input"
                        type="password"
                        autoComplete="new-password"
                        placeholder={
                          editingChannel?.hasPassword ? '已保存密码，留空保持不变' : '输入邮箱授权码'
                        }
                        value={channelDraft.password}
                        onChange={(e) =>
                          setChannelDraft((prev) => ({ ...prev, password: e.target.value }))
                        }
                      />
                    </div>

                    <div className="hg-ns-field">
                      <label className="hg-ns-label" htmlFor={`${controlId}-smtp-from`}>
                        发件人邮箱
                      </label>
                      <input
                        id={`${controlId}-smtp-from`}
                        data-testid="hg-ns-smtp-from"
                        className="hg-text-input"
                        type="email"
                        required
                        placeholder="nas@example.com"
                        value={channelDraft.fromAddress}
                        onChange={(e) =>
                          setChannelDraft((prev) => ({ ...prev, fromAddress: e.target.value }))
                        }
                      />
                    </div>

                    <div className="hg-ns-field">
                      <label className="hg-ns-label" htmlFor={`${controlId}-smtp-to`}>
                        收件人邮箱（多个用逗号分隔）
                      </label>
                      <input
                        id={`${controlId}-smtp-to`}
                        data-testid="hg-ns-smtp-to"
                        className="hg-text-input"
                        type="text"
                        required
                        placeholder="owner@example.com, ops@example.com"
                        value={channelDraft.toAddresses}
                        onChange={(e) =>
                          setChannelDraft((prev) => ({ ...prev, toAddresses: e.target.value }))
                        }
                      />
                    </div>
                  </>
                ) : channelDraft.kind === 'telegram' ? (
                  <>
                    <div className="hg-ns-field">
                      <label className="hg-ns-label" htmlFor={`${controlId}-tg-token`}>
                        Bot Token
                      </label>
                      <input
                        id={`${controlId}-tg-token`}
                        data-testid="hg-ns-tg-token"
                        className="hg-text-input"
                        type="password"
                        autoComplete="new-password"
                        required={!editingChannel?.hasBotToken}
                        placeholder={
                          editingChannel?.hasBotToken
                            ? '已保存 Bot Token，留空保持不变'
                            : '123456789:AA...'
                        }
                        value={channelDraft.botToken}
                        onChange={(e) =>
                          setChannelDraft((prev) => ({ ...prev, botToken: e.target.value }))
                        }
                      />
                    </div>

                    <div className="hg-ns-field">
                      <label className="hg-ns-label" htmlFor={`${controlId}-tg-chat`}>
                        Chat ID
                      </label>
                      <input
                        id={`${controlId}-tg-chat`}
                        data-testid="hg-ns-tg-chat"
                        className="hg-text-input"
                        type="text"
                        required
                        placeholder="例如：123456789 或 -100..."
                        value={channelDraft.chatId}
                        onChange={(e) =>
                          setChannelDraft((prev) => ({ ...prev, chatId: e.target.value }))
                        }
                      />
                    </div>

                    <div className="hg-ns-field is-full">
                      <label className="hg-ns-label" htmlFor={`${controlId}-tg-api`}>
                        API 基础地址（可选）
                      </label>
                      <input
                        id={`${controlId}-tg-api`}
                        className="hg-text-input"
                        type="url"
                        placeholder="https://api.telegram.org"
                        value={channelDraft.apiBaseUrl}
                        onChange={(e) =>
                          setChannelDraft((prev) => ({ ...prev, apiBaseUrl: e.target.value }))
                        }
                      />
                    </div>
                  </>
                ) : (
                  <>
                    <div className="hg-ns-field is-full">
                      <label className="hg-ns-label" htmlFor={`${controlId}-wh-url`}>
                        Webhook URL
                      </label>
                      <input
                        id={`${controlId}-wh-url`}
                        data-testid="hg-ns-wh-url"
                        className="hg-text-input"
                        type="url"
                        required={!editingChannel?.hasUrl}
                        placeholder={
                          editingChannel?.hasUrl
                            ? `已保存 (${editingChannel.maskedUrl ?? '***'})，留空保持不变`
                            : activePreset.urlPlaceholder
                        }
                        value={channelDraft.url}
                        onChange={(e) =>
                          setChannelDraft((prev) => ({ ...prev, url: e.target.value }))
                        }
                      />
                    </div>

                    {channelDraft.kind === 'bark' ? (
                      <div className="hg-ns-field">
                        <label className="hg-ns-label" htmlFor={`${controlId}-bark-group`}>
                          通知分组（可选）
                        </label>
                        <input
                          id={`${controlId}-bark-group`}
                          className="hg-text-input"
                          type="text"
                          placeholder="Xiaomi NAS Hub"
                          value={channelDraft.group}
                          onChange={(e) =>
                            setChannelDraft((prev) => ({ ...prev, group: e.target.value }))
                          }
                        />
                      </div>
                    ) : null}

                    {activePreset.secretLabel ? (
                      <div className="hg-ns-field is-full">
                        <label className="hg-ns-label" htmlFor={`${controlId}-wh-secret`}>
                          {activePreset.secretLabel}
                        </label>
                        <input
                          id={`${controlId}-wh-secret`}
                          className="hg-text-input"
                          type="password"
                          autoComplete="new-password"
                          placeholder={
                            editingChannel?.hasSecret
                              ? '已保存密钥，留空保持不变'
                              : activePreset.secretHint
                          }
                          value={channelDraft.secret}
                          onChange={(e) =>
                            setChannelDraft((prev) => ({ ...prev, secret: e.target.value }))
                          }
                        />
                      </div>
                    ) : null}

                    {channelDraft.kind === 'webhook' ? (
                      <>
                        <div className="hg-ns-field">
                          <label className="hg-ns-label" htmlFor={`${controlId}-wh-hdr-name`}>
                            自定义请求头名称（可选）
                          </label>
                          <input
                            id={`${controlId}-wh-hdr-name`}
                            className="hg-text-input"
                            type="text"
                            placeholder="例如：Authorization 或 X-Webhook-Token"
                            value={channelDraft.customHeaderName}
                            onChange={(e) =>
                              setChannelDraft((prev) => ({
                                ...prev,
                                customHeaderName: e.target.value,
                              }))
                            }
                          />
                        </div>
                        <div className="hg-ns-field">
                          <label className="hg-ns-label" htmlFor={`${controlId}-wh-hdr-val`}>
                            自定义请求头值（可选）
                          </label>
                          <input
                            id={`${controlId}-wh-hdr-val`}
                            className="hg-text-input"
                            type="password"
                            autoComplete="new-password"
                            placeholder={
                              editingChannel?.hasCustomHeaderValue
                                ? '已保存请求头值，留空保持不变'
                                : '例如：Bearer your-token'
                            }
                            value={channelDraft.customHeaderValue}
                            onChange={(e) =>
                              setChannelDraft((prev) => ({
                                ...prev,
                                customHeaderValue: e.target.value,
                              }))
                            }
                          />
                        </div>
                      </>
                    ) : null}
                  </>
                )}

                <div className="hg-ns-field is-full">
                  <HyperGlassCheckbox
                    checked={channelDraft.enabled}
                    onChange={(checked) =>
                      setChannelDraft((prev) => ({ ...prev, enabled: checked }))
                    }
                    label="启用此推送通道"
                  />
                </div>
              </div>

              <div className="hg-ns-form-actions">
                <button
                  type="button"
                  className="hg-btn hg-btn-glass hg-btn-sm"
                  disabled={busy}
                  onClick={() => {
                    setChannelFormOpen(false);
                    setEditingChannel(null);
                  }}
                >
                  取消
                </button>
                <button
                  type="submit"
                  className="hg-btn hg-btn-primary hg-btn-sm"
                  data-testid="hg-ns-save-channel-btn"
                  disabled={busy}
                >
                  {busy ? '正在保存…' : '保存通道'}
                </button>
              </div>
            </form>
          ) : null}

          <div className="hg-ns-list" data-testid="hg-ns-channel-list">
            {channels.length === 0 ? (
              <div className="hg-ns-empty">
                尚未配置外部推送通道。点击右上角「添加通道」接入 Bark、钉钉、飞书、企业微信、Telegram、自定义 Webhook 或 SMTP 邮件。
              </div>
            ) : (
              channels.map((ch) => {
                const preset = getChannelPresetMeta(ch.kind);
                const isTesting = testingChannelId === ch.id;
                return (
                  <div
                    key={ch.id}
                    className={`hg-ns-card${ch.enabled ? '' : ' is-disabled'}`}
                    data-testid={`hg-ns-channel-card-${ch.id}`}
                  >
                    <div className="hg-ns-card-head">
                      <div className="hg-ns-card-title-group">
                        <div className="hg-ns-card-title-row">
                          <span className="hg-ns-card-name">{ch.name}</span>
                          <span className="hg-dm-status-pill hg-pill-system">
                            {preset.shortLabel}
                          </span>
                          <span
                            className={`hg-dm-status-pill ${
                              ch.enabled ? 'hg-pill-ok' : 'hg-pill-muted'
                            }`}
                          >
                            {ch.enabled ? '已启用' : '已停用'}
                          </span>
                        </div>
                        <span className="hg-ns-card-target">
                          {formatChannelTargetSummary(ch)}
                        </span>
                      </div>

                      <div className="hg-ns-card-actions">
                        <button
                          type="button"
                          className="hg-btn hg-btn-glass hg-btn-sm"
                          disabled={busy || isTesting}
                          data-testid={`hg-ns-test-channel-${ch.id}`}
                          onClick={() => void handleTestChannel(ch)}
                        >
                          {isTesting ? '发送中…' : '发送测试'}
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-glass hg-btn-sm"
                          disabled={busy || isTesting}
                          onClick={() => void handleToggleChannel(ch)}
                        >
                          {ch.enabled ? '停用' : '启用'}
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-glass hg-btn-sm"
                          disabled={busy || isTesting}
                          onClick={() => handleOpenEditChannel(ch)}
                        >
                          编辑
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-danger hg-btn-sm"
                          disabled={busy || isTesting}
                          onClick={() => void handleDeleteChannel(ch)}
                        >
                          删除
                        </button>
                      </div>
                    </div>

                    <div className="hg-ns-delivery-row hg-tabular-nums">
                      <span>最近投递：</span>
                      {ch.lastDeliveryStatus === 'succeeded' ? (
                        <span className="hg-dm-status-pill hg-pill-ok">成功</span>
                      ) : ch.lastDeliveryStatus === 'failed' ? (
                        <span className="hg-dm-status-pill hg-pill-danger">失败</span>
                      ) : (
                        <span className="hg-dm-status-pill hg-pill-muted">未发送</span>
                      )}
                      <span>{formatAlertTimestamp(ch.lastDeliveryAtMs)}</span>
                      {ch.lastDeliveryStatus === 'failed' && ch.lastDeliveryError ? (
                        <span className="hg-ns-delivery-error">
                          · {ch.lastDeliveryError}
                        </span>
                      ) : null}
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>
      ) : (
        <div
          id={segmentedPanelId(controlId, 'rules')}
          role="tabpanel"
          aria-labelledby={segmentedTabId(controlId, 'rules')}
        >
          <p className="hg-ns-intro">
            当插件中心或插件任务进入「失败」「重启中断」或「已完成」状态时，Hub 会按启用的路由规则后台异步投递，并对相同通知自动去重防刷屏。
          </p>

          {ruleFormOpen ? (
            <form
              className="hg-ns-form"
              onSubmit={handleSaveRule}
              data-testid="hg-ns-rule-form"
            >
              <h3 className="hg-ns-form-title">
                {ruleDraft.id ? '编辑路由规则' : '新建路由规则'}
              </h3>

              <div className="hg-ns-form-grid">
                <div className="hg-ns-field is-full">
                  <label className="hg-ns-label" htmlFor={`${controlId}-rule-name`}>
                    规则名称
                  </label>
                  <input
                    id={`${controlId}-rule-name`}
                    data-testid="hg-ns-rule-name"
                    className="hg-text-input"
                    type="text"
                    required
                    maxLength={64}
                    placeholder="例如：紧急失败推送到手机 / 全部完成发送邮件"
                    value={ruleDraft.name}
                    onChange={(e) =>
                      setRuleDraft((prev) => ({ ...prev, name: e.target.value }))
                    }
                  />
                </div>

                <div className="hg-ns-field is-full">
                  <span className="hg-ns-label">触发状态（至少选择一项）</span>
                  <div className="hg-ns-check-group">
                    {ALERT_STATUS_OPTIONS.map((opt) => {
                      const selected = ruleDraft.statuses.includes(opt.key);
                      return (
                        <div
                          key={opt.key}
                          className={`hg-ns-check-pill${selected ? ' is-selected' : ''}`}
                        >
                          <HyperGlassCheckbox
                            checked={selected}
                            onChange={() => toggleRuleStatus(opt.key)}
                            label={opt.label}
                          />
                        </div>
                      );
                    })}
                  </div>
                </div>

                <div className="hg-ns-field is-full">
                  <span className="hg-ns-label">事件来源</span>
                  <div className="hg-ns-check-group">
                    {availableSources.map((src) => {
                      const selected = ruleDraft.sources.includes(src.id);
                      return (
                        <div
                          key={src.id}
                          className={`hg-ns-check-pill${selected ? ' is-selected' : ''}`}
                        >
                          <HyperGlassCheckbox
                            checked={selected}
                            onChange={() => toggleRuleSource(src.id)}
                            label={src.label}
                          />
                        </div>
                      );
                    })}
                  </div>
                </div>

                <div className="hg-ns-field is-full">
                  <span className="hg-ns-label">目标推送通道（至少选择一项）</span>
                  <div className="hg-ns-check-group">
                    {channels.map((ch) => {
                      const selected = ruleDraft.channelIds.includes(ch.id);
                      return (
                        <div
                          key={ch.id}
                          className={`hg-ns-check-pill${selected ? ' is-selected' : ''}`}
                        >
                          <HyperGlassCheckbox
                            checked={selected}
                            onChange={() => toggleRuleChannel(ch.id)}
                            label={ch.enabled ? ch.name : `${ch.name}（已停用）`}
                          />
                        </div>
                      );
                    })}
                  </div>
                </div>

                <div className="hg-ns-field is-full">
                  <HyperGlassCheckbox
                    checked={ruleDraft.enabled}
                    onChange={(checked) =>
                      setRuleDraft((prev) => ({ ...prev, enabled: checked }))
                    }
                    label="启用此路由规则"
                  />
                </div>
              </div>

              <div className="hg-ns-form-actions">
                <button
                  type="button"
                  className="hg-btn hg-btn-glass hg-btn-sm"
                  disabled={busy}
                  onClick={() => setRuleFormOpen(false)}
                >
                  取消
                </button>
                <button
                  type="submit"
                  className="hg-btn hg-btn-primary hg-btn-sm"
                  data-testid="hg-ns-save-rule-btn"
                  disabled={busy}
                >
                  {busy ? '正在保存…' : '保存规则'}
                </button>
              </div>
            </form>
          ) : null}

          <div className="hg-ns-list" data-testid="hg-ns-rule-list">
            {channels.length === 0 ? (
              <div className="hg-ns-empty">
                请先在「推送通道」标签页添加至少一个外部推送通道，再配置路由规则。
              </div>
            ) : rules.length === 0 ? (
              <div className="hg-ns-empty">
                尚未配置路由规则。点击右上角「添加规则」将失败或完成事件路由到指定通道。
              </div>
            ) : (
              rules.map((rule) => (
                <div
                  key={rule.id}
                  className={`hg-ns-card${rule.enabled ? '' : ' is-disabled'}`}
                  data-testid={`hg-ns-rule-card-${rule.id}`}
                >
                  <div className="hg-ns-card-head">
                    <div className="hg-ns-card-title-group">
                      <div className="hg-ns-card-title-row">
                        <span className="hg-ns-card-name">{rule.name}</span>
                        <span
                          className={`hg-dm-status-pill ${
                            rule.enabled ? 'hg-pill-ok' : 'hg-pill-muted'
                          }`}
                        >
                          {rule.enabled ? '已启用' : '已停用'}
                        </span>
                      </div>
                      <div className="hg-ns-rule-meta">
                        {rule.statuses.map((st) => {
                          const meta = ALERT_STATUS_OPTIONS.find((o) => o.key === st);
                          return (
                            <span
                              key={st}
                              className={`hg-dm-status-pill ${meta?.pillClass ?? 'hg-pill-system'}`}
                            >
                              {meta?.label ?? st}
                            </span>
                          );
                        })}
                        {rule.sources.map((src) => (
                          <span key={src} className="hg-ns-chip">
                            来源：{sourceLabelMap.get(src) ?? src}
                          </span>
                        ))}
                        {rule.channelIds.map((cid) => (
                          <span key={cid} className="hg-ns-chip">
                            通道：{channelMap.get(cid)?.name ?? cid}
                          </span>
                        ))}
                      </div>
                    </div>

                    <div className="hg-ns-card-actions">
                      <button
                        type="button"
                        className="hg-btn hg-btn-glass hg-btn-sm"
                        disabled={busy}
                        onClick={() => void handleToggleRule(rule)}
                      >
                        {rule.enabled ? '停用' : '启用'}
                      </button>
                      <button
                        type="button"
                        className="hg-btn hg-btn-glass hg-btn-sm"
                        disabled={busy}
                        onClick={() => handleOpenEditRule(rule)}
                      >
                        编辑
                      </button>
                      <button
                        type="button"
                        className="hg-btn hg-btn-danger hg-btn-sm"
                        disabled={busy}
                        onClick={() => void handleDeleteRule(rule)}
                      >
                        删除
                      </button>
                    </div>
                  </div>
                </div>
              ))
            )}
          </div>
        </div>
      )}
    </HyperGlassModal>
  );
};
