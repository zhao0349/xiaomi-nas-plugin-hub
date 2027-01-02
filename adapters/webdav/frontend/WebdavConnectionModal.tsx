import React from 'react';
import { AdaptivePicker } from '../../../frontend/src/components/AdaptivePicker';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import { HyperGlassTextarea } from '../../../frontend/src/components/HyperGlassTextarea';
import type { useFormValidation } from '../../../frontend/src/lib/useFormValidation';
import {
  PROVIDER_OPTIONS,
  PROVIDERS,
  type WebdavConnection,
  type WebdavEditPasswordPolicy,
  type WebdavProvider,
} from './webdavModels';

export type ConnFieldKey = 'name' | 'url' | 'user' | 'pass' | 'credential';

export interface WebdavConnectionModalProps {
  isOpen: boolean;
  editingConn: WebdavConnection | null;
  mutationBusy: boolean;
  connProvider: WebdavProvider;
  dav: boolean;
  oauth: boolean;
  connNameInput: string;
  connUrlInput: string;
  connUserInput: string;
  connPassInput: string;
  credential: string;
  editPasswordPolicy: WebdavEditPasswordPolicy;
  connFormRef: React.RefObject<HTMLDivElement | null>;
  connErrorId: string;
  connValidation: ReturnType<typeof useFormValidation<ConnFieldKey>>;
  onClose: () => void;
  onSave: () => void;
  onProviderChange: (next: WebdavProvider) => void;
  onNameChange: (value: string) => void;
  onUrlChange: (value: string) => void;
  onUserChange: (value: string) => void;
  onPassChange: (value: string) => void;
  onCredentialChange: (value: string) => void;
}

export const WebdavConnectionModal: React.FC<WebdavConnectionModalProps> = ({
  isOpen,
  editingConn,
  mutationBusy,
  connProvider,
  dav,
  oauth,
  connNameInput,
  connUrlInput,
  connUserInput,
  connPassInput,
  credential,
  editPasswordPolicy,
  connFormRef,
  connErrorId,
  connValidation,
  onClose,
  onSave,
  onProviderChange,
  onNameChange,
  onUrlChange,
  onUserChange,
  onPassChange,
  onCredentialChange,
}) => (
  <HyperGlassModal
    isOpen={isOpen}
    modalId="webdav-connection-modal"
    title={editingConn ? `编辑远程 ${PROVIDERS[connProvider]} 连接` : '添加网盘或 WebDAV 连接'}
    subtitle="凭据保存在 NAS 的专用文件中，文件权限为 0600。保存后可通过浏览文件验证授权。"
    triggerElementId={
      editingConn ? `webdav-edit-conn-${editingConn.id}` : 'webdav-open-conn-modal-btn'
    }
    closeDisabled={mutationBusy}
    backdropTestId="webdav-conn-modal-overlay"
    dialogTestId="webdav-conn-modal"
    closeAriaLabel={editingConn ? '关闭编辑连接弹窗' : '关闭添加连接弹窗'}
    onClose={onClose}
    footerError={connValidation.activeError}
    footerErrorId={connErrorId}
    footerErrorTestId="webdav-conn-modal-error"
    footer={({ onRequestClose }) => (
      <>
        <button type="button" className="hg-btn" disabled={mutationBusy} onClick={onRequestClose}>
          取消
        </button>
        <button
          type="button"
          className="hg-btn hg-btn-primary"
          disabled={mutationBusy}
          onClick={onSave}
          data-testid="webdav-conn-save-btn"
        >
          {mutationBusy ? '正在保存…' : editingConn ? '保存修改' : '保存连接'}
        </button>
      </>
    )}
  >
    <div ref={connFormRef} className="hg-workbench-stack" style={{ gap: 12 }}>
      <div>
        <label className="hg-field-label" htmlFor="webdav-conn-provider">
          服务类型
        </label>
        <AdaptivePicker<WebdavProvider>
          id="webdav-conn-provider"
          sheetTitle="选择服务类型"
          variant="dual-line"
          options={PROVIDER_OPTIONS}
          value={connProvider}
          disabled={mutationBusy || !!editingConn}
          onChange={onProviderChange}
          testId="webdav-conn-provider-picker"
        />
      </div>
      <div>
        <label className="hg-field-label" htmlFor="webdav-conn-name-input">
          连接名称
        </label>
        <input
          id="webdav-conn-name-input"
          type="text"
          className="hg-input"
          placeholder="例如：家庭备份盘"
          value={connNameInput}
          disabled={mutationBusy}
          {...connValidation.getFieldAriaProps('name', { errorId: connErrorId })}
          onChange={(e) => onNameChange(e.target.value)}
        />
      </div>
      {dav && (
        <div>
          <label className="hg-field-label" htmlFor="webdav-conn-url-input">
            WebDAV 服务地址
          </label>
          <input
            id="webdav-conn-url-input"
            type="url"
            className="hg-input hg-tabular-nums"
            placeholder={
              connProvider === 'openlist'
                ? 'https://openlist.example.com/dav/'
                : 'https://dav.example.com/webdav'
            }
            value={connUrlInput}
            disabled={mutationBusy}
            {...connValidation.getFieldAriaProps('url', { errorId: connErrorId })}
            onChange={(e) => onUrlChange(e.target.value)}
          />
        </div>
      )}
      {!oauth && (
        <>
          <div>
            <label className="hg-field-label" htmlFor="webdav-conn-user-input">
              {dav ? '用户名（可选）' : 'PikPak 账号'}
            </label>
            <input
              id="webdav-conn-user-input"
              type="text"
              className="hg-input"
              value={connUserInput}
              disabled={mutationBusy}
              {...connValidation.getFieldAriaProps('user', { errorId: connErrorId })}
              onChange={(e) => onUserChange(e.target.value)}
            />
          </div>
          <div>
            <label className="hg-field-label" htmlFor="webdav-conn-pass-input">
              访问密码 / 应用专用口令
              {editPasswordPolicy.requiresPasswordReentry
                ? '（需重新输入）'
                : editPasswordPolicy.canKeepExistingPassword
                  ? '（留空可保留原密码）'
                  : '（可选）'}
            </label>
            <input
              id="webdav-conn-pass-input"
              type="password"
              className="hg-input"
              placeholder={
                editingConn
                  ? editPasswordPolicy.requiresPasswordReentry
                    ? '请重新输入访问密码'
                    : editPasswordPolicy.canKeepExistingPassword
                      ? '留空则保留当前已保存密码'
                      : '如需认证请输入密码'
                  : undefined
              }
              value={connPassInput}
              disabled={mutationBusy}
              {...connValidation.getFieldAriaProps('pass', { errorId: connErrorId })}
              onChange={(e) => onPassChange(e.target.value)}
            />
            <div
              className={`hg-field-hint${
                editPasswordPolicy.requiresPasswordReentry ? ' is-warn' : ''
              }`}
              data-testid="webdav-conn-password-hint"
            >
              {dav ? editPasswordPolicy.hintText : '用 PikPak 账号和密码登录。'}
            </div>
          </div>
        </>
      )}
      {oauth && (
        <div>
          <label className="hg-field-label" htmlFor="webdav-conn-credential-input">
            授权配置{editingConn ? '（留空沿用原授权）' : ''}
          </label>
          <HyperGlassTextarea
            id="webdav-conn-credential-input"
            variant="code"
            rows={5}
            value={credential}
            autoComplete="off"
            spellCheck={false}
            disabled={mutationBusy}
            {...connValidation.getFieldAriaProps('credential', { errorId: connErrorId })}
            onChange={(e) => onCredentialChange(e.target.value)}
          />
          <div className="hg-field-hint">
            在电脑运行 rclone config，新建 {PROVIDERS[connProvider]} 连接并按提示授权。运行 rclone
            config show 连接名称，将该连接的配置粘贴到这里。
          </div>
        </div>
      )}
    </div>
  </HyperGlassModal>
);
