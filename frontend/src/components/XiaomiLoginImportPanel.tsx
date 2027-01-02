import { HyperGlassPasswordInput } from './HyperGlassPasswordInput';
import { HyperGlassTextarea } from './HyperGlassTextarea';

export interface XiaomiLoginImportPanelProps {
  testIdPrefix: string;
  curlPlaceholder: string;
  manualHint: string;
  curlText: string;
  manualUid: string;
  manualPassToken: string;
  manualDeviceId: string;
  onCurlChange: (value: string) => void;
  onUidChange: (value: string) => void;
  onDeviceIdChange: (value: string) => void;
  onPassTokenChange: (value: string) => void;
}

export function XiaomiLoginImportPanel({
  testIdPrefix,
  curlPlaceholder,
  manualHint,
  curlText,
  manualUid,
  manualPassToken,
  manualDeviceId,
  onCurlChange,
  onUidChange,
  onDeviceIdChange,
  onPassTokenChange,
}: XiaomiLoginImportPanelProps) {
  return (
    <div className="xiaomi-login-stack">
      <label className="xiaomi-login-field">
        <span className="xiaomi-login-label">粘贴 DevTools cURL（可选，推荐）</span>
        <HyperGlassTextarea
          rows={4}
          variant="code"
          value={curlText}
          onChange={(e) => onCurlChange(e.target.value)}
          placeholder={curlPlaceholder}
          data-testid={`${testIdPrefix}-import-curl-input`}
        />
      </label>
      <p className="xiaomi-login-hint">{manualHint}</p>
      <div className="xiaomi-login-row">
        <label className="xiaomi-login-field xiaomi-login-grow">
          <span className="xiaomi-login-label">userId</span>
          <input
            type="text"
            className="hg-input"
            value={manualUid}
            onChange={(e) => onUidChange(e.target.value)}
            placeholder="数字 ID"
            data-testid={`${testIdPrefix}-import-uid-input`}
          />
        </label>
        <label className="xiaomi-login-field xiaomi-login-grow">
          <span className="xiaomi-login-label">deviceId（可选）</span>
          <input
            type="text"
            className="hg-input"
            value={manualDeviceId}
            onChange={(e) => onDeviceIdChange(e.target.value)}
            placeholder="留空自动生成"
            data-testid={`${testIdPrefix}-import-device-input`}
          />
        </label>
      </div>
      <div className="xiaomi-login-field">
        <label htmlFor={`${testIdPrefix}-import-passtoken`} className="xiaomi-login-label">passToken</label>
        <HyperGlassPasswordInput
          id={`${testIdPrefix}-import-passtoken`}
          className="hg-input"
          value={manualPassToken}
          onChange={(e) => onPassTokenChange(e.target.value)}
          placeholder="粘贴 passToken"
          revealLabel="显示令牌"
          hideLabel="隐藏令牌"
          data-testid={`${testIdPrefix}-import-passtoken-input`}
        />
      </div>
    </div>
  );
}
