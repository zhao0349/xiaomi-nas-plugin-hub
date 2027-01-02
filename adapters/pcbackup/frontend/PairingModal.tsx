import React from 'react';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import { HyperGlassTextarea } from '../../../frontend/src/components/HyperGlassTextarea';
import type { useFormValidation } from '../../../frontend/src/lib/useFormValidation';
import {
  formatRemainingPairingSeconds,
  type PcBackupPairingBundleResult,
} from './model';
import { OpenCompanionLink } from './OpenCompanionLink';

export interface PairingModalProps {
  isOpen: boolean;
  pairingBusy: boolean;
  pairingModalError: string | null;
  pairingErrorId: string;
  pairingFormRef: React.RefObject<HTMLDivElement | null>;
  pairingTextareaRef: React.RefObject<HTMLTextAreaElement | null>;
  pairingValidation: ReturnType<typeof useFormValidation<'nasUrl'>>;
  lanTlsCertSha256: string;
  lanTlsPort: number;
  pairingNasUrl: string;
  pairingLabel: string;
  pairingBundleResult: PcBackupPairingBundleResult | null;
  nowSec: number;
  onWindows: boolean;
  onChangeNasUrl: (value: string) => void;
  onChangeLabel: (value: string) => void;
  onGeneratePairing: () => void;
  onCopyPairingBundle: () => void;
  onClose: () => void;
}

export const PairingModal: React.FC<PairingModalProps> = ({
  isOpen,
  pairingBusy,
  pairingModalError,
  pairingErrorId,
  pairingFormRef,
  pairingTextareaRef,
  pairingValidation,
  lanTlsCertSha256,
  lanTlsPort,
  pairingNasUrl,
  pairingLabel,
  pairingBundleResult,
  nowSec,
  onWindows,
  onChangeNasUrl,
  onChangeLabel,
  onGeneratePairing,
  onCopyPairingBundle,
  onClose,
}) => {
  return (
    <HyperGlassModal
      isOpen={isOpen}
      modalId="pcbackup-pairing-modal"
      title="配对新的 Windows 电脑伴侣"
      subtitle="生成包含 TLS 证书指纹的 10 分钟一次性配对串"
      size="wide"
      closeDisabled={pairingBusy}
      triggerElementId="pcbackup-open-pairing-btn"
      backdropTestId="pcbackup-pairing-backdrop"
      dialogTestId="pcbackup-pairing-dialog"
      onClose={onClose}
      footerError={pairingModalError}
      footerErrorId={pairingErrorId}
      footerErrorTestId="pcbackup-pairing-error"
      footer={({ onRequestClose }) => (
        <>
          <button type="button" className="hg-btn" disabled={pairingBusy} onClick={onRequestClose}>
            关闭
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-primary"
            disabled={pairingBusy}
            onClick={onGeneratePairing}
            data-testid="pcbackup-generate-pairing-btn"
          >
            <span>{pairingBusy ? '正在生成…' : '生成 10 分钟一次性配对串'}</span>
          </button>
        </>
      )}
    >
      <div ref={pairingFormRef} className="hg-workbench-stack">
        <div className="hg-plugin-info-list">
          <div className="hg-plugin-info-row" style={{ flexWrap: 'wrap' }}>
            <span>NAS 局域网 HTTPS 证书 SHA-256 指纹</span>
            <strong
              className="hg-info-code"
              style={{ overflowWrap: 'anywhere', wordBreak: 'break-all' }}
              data-testid="pcbackup-lan-cert-fp"
            >
              {lanTlsCertSha256 || '未检测到局域网 HTTPS 证书指纹'}
            </strong>
          </div>
        </div>

        <div>
          <label className="hg-field-label" htmlFor="pcbackup-pairing-nas-url">
            电脑访问 NAS 的局域网 HTTPS 地址（仅允许 https://）
          </label>
          <input
            id="pcbackup-pairing-nas-url"
            type="text"
            className="hg-input hg-tabular-nums"
            value={pairingNasUrl}
            disabled={pairingBusy}
            {...pairingValidation.getFieldAriaProps('nasUrl', { errorId: pairingErrorId })}
            onChange={(e) => onChangeNasUrl(e.target.value)}
            placeholder={`例如 https://192.168.31.10:${lanTlsPort}`}
            data-testid="pcbackup-pairing-nas-url"
          />
        </div>

        <div>
          <label className="hg-field-label" htmlFor="pcbackup-pairing-label">
            备注名称（可选，如「书房工作机」）
          </label>
          <input
            id="pcbackup-pairing-label"
            type="text"
            className="hg-input"
            value={pairingLabel}
            disabled={pairingBusy}
            onChange={(e) => onChangeLabel(e.target.value)}
            placeholder="可选配对备注"
            data-testid="pcbackup-pairing-label"
          />
        </div>

        {pairingBundleResult ? (
          <div className="hg-route-summary-box" data-testid="pcbackup-pairing-result">
            <div className="hg-route-summary-row" style={{ flexWrap: 'wrap' }}>
              <strong>一次性配对串（单次兑换后立即失效）</strong>
              <span className="hg-dm-status-pill hg-pill-system hg-tabular-nums">
                剩余有效期：{formatRemainingPairingSeconds(pairingBundleResult.deadlineSec, nowSec)}
              </span>
            </div>
            <label className="hg-field-label" htmlFor="pcbackup-pairing-bundle-text">
              复制下方完整字符串并粘贴至 Windows 伴侣客户端：
            </label>
            <HyperGlassTextarea
              ref={pairingTextareaRef}
              id="pcbackup-pairing-bundle-text"
              variant="code"
              readOnly
              rows={4}
              style={{ wordBreak: 'break-all' }}
              value={pairingBundleResult.pairingBundle}
              data-testid="pcbackup-pairing-bundle-text"
            />
            <div className="hg-wb-actions">
              <button
                type="button"
                className="hg-btn hg-btn-sm hg-btn-primary"
                disabled={nowSec >= pairingBundleResult.deadlineSec}
                onClick={onCopyPairingBundle}
                data-testid="pcbackup-copy-pairing-btn"
              >
                <HyperGlassIcon name="copy" size={14} />
                <span>复制配对串</span>
              </button>
              {onWindows && <OpenCompanionLink />}
            </div>
            <div
              className="hg-modal-info-box"
              role="status"
              data-testid="pcbackup-pairing-copy-notice"
            >
              {nowSec >= pairingBundleResult.deadlineSec
                ? '配对串已过期，请重新生成。'
                : '配对串包含 NAS 局域网 HTTPS 证书指纹，请复制到 Windows 伴侣客户端。'}
            </div>
          </div>
        ) : (
          <div className="hg-modal-info-box">
            操作步骤：1. 点击下方生成配对串 → 2. 在 Windows 解压启动伴侣并粘贴配对 → 3. 在伴侣端授权本机文件夹后回到此页创建任务。
          </div>
        )}
      </div>
    </HyperGlassModal>
  );
};
