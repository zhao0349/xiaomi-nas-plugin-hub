import React from 'react';
import { AdaptivePicker } from '../../components/AdaptivePicker';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { HyperGlassNumberInput } from '../../components/HyperGlassNumberInput';
import { HyperGlassTextarea } from '../../components/HyperGlassTextarea';
import { SegmentedControl } from '../../components/SegmentedControl';
import {
  DOCKER_RESTART_POLICY_OPTIONS,
  type DockerHostPrivilegeStatus,
  type DockerNetworkItem,
  type DockerVolumeItem,
} from '../../lib/pluginWorkbenches';
import { DOCKER_MAX_MEMORY_LIMIT_MIB } from '../../lib/dockerStandalone';
import type {
  DockerWizardStep,
  useDockerStandaloneWizard,
} from './useDockerStandaloneWizard';

interface DockerContainerWizardModalProps {
  wizard: ReturnType<typeof useDockerStandaloneWizard>;
  hostPrivilege: DockerHostPrivilegeStatus | null;
  networks: DockerNetworkItem[];
  volumes: DockerVolumeItem[];
}

export const DockerContainerWizardModal: React.FC<DockerContainerWizardModalProps> = ({
  wizard,
  hostPrivilege,
  networks,
  volumes,
}) => {
  const {
    wizardOpen: isOpen,
    wizardMode: mode,
    wizardStep: step,
    wizardTargetId: targetId,
    wizardName: name,
    wizardImage: image,
    wizardRestartPolicy: restartPolicy,
    wizardStartImmediately: startImmediately,
    wizardCpuInput: cpuInput,
    wizardMemMibInput: memMibInput,
    wizardNetwork: network,
    wizardPorts: ports,
    wizardMounts: mounts,
    wizardEnv: env,
    wizardImportOpen: importOpen,
    wizardImportJsonText: importJsonText,
    wizardError: error,
    wizardBusy: busy,
    wizardFileInputRef: fileInputRef,
    nextWizardRowId: nextRowId,
    handleCloseWizard: onClose,
    handleSelectWizardStep: onStepChange,
    handleWizardNextStep: onNextStep,
    setWizardName: onNameChange,
    setWizardImage: onImageChange,
    setWizardRestartPolicy: onRestartPolicyChange,
    setWizardStartImmediately: onStartImmediatelyChange,
    setWizardCpuInput: onCpuInputChange,
    setWizardMemMibInput: onMemMibInputChange,
    setWizardNetwork: onNetworkChange,
    setWizardPorts: onPortsChange,
    setWizardMounts: onMountsChange,
    setWizardEnv: onEnvChange,
    handleImportWizardJsonTextChange: onImportJsonTextChange,
    handleImportWizardJsonText: onImportJsonTextApply,
    handleImportWizardJsonFile: onImportJsonFile,
  } = wizard;
  const onPrevStep = () => wizard.setWizardStep((s) => (s === 'storage' ? 'network' : 'basic'));
  const onSubmit = () => void wizard.handleSubmitContainerWizard();
  const onToggleImportOpen = () => wizard.setWizardImportOpen((v) => !v);
  return (
  <HyperGlassModal
    isOpen={isOpen}
    modalId="docker-container-wizard-modal"
    title={
      mode === 'edit'
        ? `编辑独立容器 · ${name || targetId}`
        : mode === 'duplicate'
          ? '复制容器配置并创建新实例'
          : '新建单容器向导'
    }
    subtitle={
      mode === 'edit'
        ? '提交后将按新配置安全重建容器；若启动或健康核验失败，自动使用 v=0 清理失败实例并回滚至原容器'
        : '无需编写 Compose YAML，按步骤配置镜像、资源限制、端口、挂载与环境变量'
    }
    backdropTestId="docker-container-wizard-modal"
    dialogTestId="docker-container-wizard-dialog"
    closeDisabled={busy}
    closeAriaLabel="关闭单容器配置向导"
    onClose={onClose}
    footer={({ onRequestClose }) => (
      <>
        <button type="button" className="hg-btn" disabled={busy} onClick={onRequestClose}>
          取消
        </button>
        {step !== 'basic' ? (
          <button
            type="button"
            className="hg-btn"
            disabled={busy}
            onClick={onPrevStep}
            data-testid="docker-wizard-prev-btn"
          >
            上一步
          </button>
        ) : null}
        {step !== 'storage' ? (
          <button
            type="button"
            className="hg-btn hg-btn-primary"
            disabled={busy}
            onClick={onNextStep}
            data-testid="docker-wizard-next-btn"
          >
            下一步
          </button>
        ) : (
          <button
            type="button"
            className="hg-btn hg-btn-primary"
            disabled={busy || !name.trim() || !image.trim()}
            onClick={onSubmit}
            data-testid="docker-wizard-submit-btn"
          >
            <span>
              {busy
                ? mode === 'edit'
                  ? '正在安全重建…'
                  : '正在创建容器…'
                : mode === 'edit'
                  ? '确认编辑并重建'
                  : startImmediately
                    ? '创建并启动容器'
                    : '仅创建容器'}
            </span>
          </button>
        )}
      </>
    )}
  >
    <div className="hg-workbench-stack" style={{ gap: 14 }}>
      <div className="hg-wb-toolbar" style={{ flexWrap: 'wrap', gap: 10 }}>
        <SegmentedControl
          idPrefix="docker-wizard-steps"
          ariaLabel="容器向导步骤"
          value={step}
          onChange={(next) => onStepChange(next as DockerWizardStep)}
          options={[
            { id: 'basic', label: '1. 基本与限制', testId: 'docker-wizard-step-basic' },
            { id: 'network', label: '2. 端口与网络', testId: 'docker-wizard-step-network' },
            { id: 'storage', label: '3. 挂载与环境', testId: 'docker-wizard-step-storage' },
          ]}
        />
        {mode !== 'edit' ? (
          <div className="hg-wb-actions">
            <input
              ref={fileInputRef}
              type="file"
              accept=".json,application/json"
              style={{ display: 'none' }}
              disabled={busy}
              onChange={onImportJsonFile}
              data-testid="docker-wizard-import-file-input"
            />
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              disabled={busy}
              onClick={() => fileInputRef.current?.click()}
              data-testid="docker-wizard-import-file-btn"
            >
              导入 JSON 文件
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              disabled={busy}
              onClick={onToggleImportOpen}
              data-testid="docker-wizard-import-paste-toggle"
            >
              {importOpen ? '收起粘贴区' : '粘贴 JSON'}
            </button>
          </div>
        ) : null}
      </div>

      {importOpen ? (
        <div className="hg-modal-info-box hg-workbench-stack" style={{ gap: 8 }}>
          <label className="hg-field-label" htmlFor="docker-wizard-import-textarea">
            粘贴导出的 dockerctl 容器配置 JSON
          </label>
          <HyperGlassTextarea
            id="docker-wizard-import-textarea"
            rows={5}
            disabled={busy}
            placeholder='{"schemaVersion": 1, "kind": "dockerctl.container-config", "name": "my-app", "image": "nginx:alpine", ...}'
            value={importJsonText}
            onChange={(e) => onImportJsonTextChange(e.target.value)}
            data-testid="docker-wizard-import-textarea"
          />
          <div className="hg-wb-actions" style={{ justifyContent: 'flex-end' }}>
            <button
              type="button"
              className="hg-btn hg-btn-sm hg-btn-primary"
              disabled={busy}
              onClick={() => onImportJsonTextApply(importJsonText)}
              data-testid="docker-wizard-import-apply-btn"
            >
              解析并填充向导
            </button>
          </div>
        </div>
      ) : null}

      {step === 'basic' ? (
        <div className="hg-workbench-stack" style={{ gap: 12 }} data-testid="docker-wizard-panel-basic">
          <div className="hg-docker-wizard-grid-2">
            <div>
              <label className="hg-field-label" htmlFor="docker-wizard-name-input">
                容器名称
              </label>
              <input
                id="docker-wizard-name-input"
                type="text"
                className="hg-input hg-tabular-nums"
                placeholder="例如 nginx-home（禁止使用 miot_central）"
                value={name}
                disabled={busy}
                onChange={(e) => onNameChange(e.target.value)}
                data-testid="docker-wizard-name-input"
              />
            </div>
            <div>
              <label className="hg-field-label" htmlFor="docker-wizard-image-input">
                镜像名称与标签
              </label>
              <input
                id="docker-wizard-image-input"
                type="text"
                className="hg-input hg-tabular-nums"
                placeholder="例如 nginx:alpine"
                value={image}
                disabled={busy}
                onChange={(e) => onImageChange(e.target.value)}
                data-testid="docker-wizard-image-input"
              />
            </div>
          </div>

          <div className="hg-docker-wizard-grid-2">
            <div>
              <label className="hg-field-label" htmlFor="docker-wizard-cpu-input">
                CPU 上限（核数，留空或 0 表示不限制）
              </label>
              <HyperGlassNumberInput
                id="docker-wizard-cpu-input"
                min={0}
                max={128}
                step={0.25}
                stepperLabel="CPU 上限"
                inputClassName="hg-tabular-nums"
                placeholder="例如 1.5"
                value={cpuInput}
                disabled={busy}
                onChange={onCpuInputChange}
                data-testid="docker-wizard-cpu-input"
              />
            </div>
            <div>
              <label className="hg-field-label" htmlFor="docker-wizard-mem-input">
                内存上限（MiB，16–{DOCKER_MAX_MEMORY_LIMIT_MIB}，留空或 0 表示不限制）
              </label>
              <HyperGlassNumberInput
                id="docker-wizard-mem-input"
                min={0}
                max={DOCKER_MAX_MEMORY_LIMIT_MIB}
                step={64}
                stepperLabel="内存上限"
                inputClassName="hg-tabular-nums"
                placeholder="例如 512（保护 RP05 内存）"
                value={memMibInput}
                disabled={busy}
                onChange={onMemMibInputChange}
                data-testid="docker-wizard-mem-input"
              />
            </div>
          </div>

          <AdaptivePicker
            label="重启策略"
            sheetTitle="选择容器重启策略"
            variant="dual-line"
            options={DOCKER_RESTART_POLICY_OPTIONS}
            value={restartPolicy}
            disabled={busy}
            onChange={onRestartPolicyChange}
            testId="docker-wizard-restart-picker"
          />

          {mode !== 'edit' ? (
            <HyperGlassCheckbox
              id="docker-wizard-start-checkbox"
              checked={startImmediately}
              disabled={busy}
              onChange={onStartImmediatelyChange}
              label="创建完成后立即启动容器"
              testId="docker-wizard-start-checkbox"
            />
          ) : (
            <div className="hg-modal-info-box">
              编辑重建会保留未修改的底层镜像入口参数；若新容器启动失败或健康核验超时，服务端自动使用{' '}
              <code>v=0</code> 删除失败容器并恢复原容器，挂载卷数据不受删除影响。
            </div>
          )}
        </div>
      ) : null}

      {step === 'network' ? (
        <div className="hg-workbench-stack" style={{ gap: 12 }} data-testid="docker-wizard-panel-network">
          <div>
            <label className="hg-field-label" htmlFor="docker-wizard-network-input">
              网络模式 / 自定义网络名称
            </label>
            <input
              id="docker-wizard-network-input"
              type="text"
              className="hg-input hg-tabular-nums"
              placeholder="默认 bridge（使用 host 需先在 root SSH 批准宿主级权限模式）"
              value={network}
              disabled={busy}
              onChange={(e) => onNetworkChange(e.target.value)}
              list="docker-wizard-network-datalist"
              data-testid="docker-wizard-network-input"
            />
            <datalist id="docker-wizard-network-datalist">
              <option value="bridge" />
              <option value="none" />
              {hostPrivilege?.state === 'ENABLED' ? <option value="host" /> : null}
              {networks
                .filter((n) => !['bridge', 'none', 'host', 'miot_internal'].includes(n.name))
                .map((n) => (
                  <option key={n.id} value={n.name} />
                ))}
            </datalist>
          </div>

          <div className="hg-workbench-stack" style={{ gap: 8 }}>
            <div className="hg-wb-toolbar">
              <span className="hg-field-label" style={{ margin: 0 }}>
                端口映射（宿主机端口 -&gt; 容器端口）
              </span>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={busy}
                onClick={() =>
                  onPortsChange((prev) => [
                    ...prev,
                    { id: nextRowId('port'), hostIp: '', hostPort: '', containerPort: '', protocol: 'tcp' },
                  ])
                }
                data-testid="docker-wizard-add-port-btn"
              >
                <HyperGlassIcon name="plus" size={13} />
                <span>添加端口</span>
              </button>
            </div>
            {ports.length === 0 ? (
              <p className="hg-field-hint" style={{ margin: 0 }}>
                未配置端口映射，点击「添加端口」映射服务端口。
              </p>
            ) : (
              ports.map((row, idx) => (
                <div key={row.id} className="hg-docker-wizard-kv-row">
                  <HyperGlassNumberInput
                    min={1}
                    max={65535}
                    stepper={false}
                    inputClassName="hg-tabular-nums"
                    placeholder="宿主机端口（如 8080）"
                    aria-label={`第 ${idx + 1} 项宿主机端口`}
                    value={row.hostPort}
                    disabled={busy}
                    onChange={(value) =>
                      onPortsChange((prev) =>
                        prev.map((item) => (item.id === row.id ? { ...item, hostPort: value } : item)),
                      )
                    }
                    data-testid={`docker-wizard-port-host-${idx}`}
                  />
                  <HyperGlassNumberInput
                    min={1}
                    max={65535}
                    stepper={false}
                    inputClassName="hg-tabular-nums"
                    placeholder="容器端口（如 80）"
                    aria-label={`第 ${idx + 1} 项容器端口`}
                    value={row.containerPort}
                    disabled={busy}
                    onChange={(value) =>
                      onPortsChange((prev) =>
                        prev.map((item) => (item.id === row.id ? { ...item, containerPort: value } : item)),
                      )
                    }
                    data-testid={`docker-wizard-port-container-${idx}`}
                  />
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    disabled={busy}
                    onClick={() =>
                      onPortsChange((prev) =>
                        prev.map((item) =>
                          item.id === row.id
                            ? { ...item, protocol: item.protocol === 'tcp' ? 'udp' : 'tcp' }
                            : item,
                        ),
                      )
                    }
                  >
                    {row.protocol.toUpperCase()}
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                    disabled={busy}
                    aria-label="删除该端口映射"
                    onClick={() => onPortsChange((prev) => prev.filter((item) => item.id !== row.id))}
                  >
                    移除
                  </button>
                </div>
              ))
            )}
          </div>
        </div>
      ) : null}

      {step === 'storage' ? (
        <div className="hg-workbench-stack" style={{ gap: 14 }} data-testid="docker-wizard-panel-storage">
          <div className="hg-workbench-stack" style={{ gap: 8 }}>
            <div className="hg-wb-toolbar">
              <span className="hg-field-label" style={{ margin: 0 }}>
                存储挂载（数据池绑定目录或命名卷）
              </span>
              <div className="hg-wb-actions">
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={busy}
                  onClick={() =>
                    onMountsChange((prev) => [
                      ...prev,
                      {
                        id: nextRowId('mnt'),
                        type: 'bind',
                        source: '/nas/pool0/u10001/data/',
                        target: '',
                        readOnly: false,
                      },
                    ])
                  }
                  data-testid="docker-wizard-add-bind-btn"
                >
                  <HyperGlassIcon name="plus" size={13} />
                  <span>添加目录挂载</span>
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={busy}
                  onClick={() =>
                    onMountsChange((prev) => [
                      ...prev,
                      {
                        id: nextRowId('mnt'),
                        type: 'volume',
                        source: volumes.find((v) => !v.protected)?.name ?? '',
                        target: '',
                        readOnly: false,
                      },
                    ])
                  }
                  data-testid="docker-wizard-add-vol-btn"
                >
                  <HyperGlassIcon name="volume-disk" size={13} />
                  <span>添加命名卷</span>
                </button>
              </div>
            </div>
            <p className="hg-field-hint" style={{ margin: 0 }}>
              普通模式仅允许绑定 <code>/nas/pool0/&lt;owner&gt;/data</code> 内目录与命名卷；
              <code>/data/docker</code> 与 <code>/nas/pool0/*/bak</code> 在任何模式下均禁止挂载。
            </p>
            {mounts.map((row, idx) => (
              <div key={row.id} className="hg-docker-wizard-kv-row">
                <span className="hg-dm-status-pill hg-pill-neutral">
                  {row.type === 'volume' ? '命名卷' : '目录'}
                </span>
                <input
                  type="text"
                  className="hg-input hg-tabular-nums"
                  placeholder={row.type === 'volume' ? '命名卷名称' : '/nas/pool0/u10001/data/app'}
                  aria-label={`第 ${idx + 1} 项挂载源`}
                  value={row.source}
                  disabled={busy}
                  onChange={(e) =>
                    onMountsChange((prev) =>
                      prev.map((item) => (item.id === row.id ? { ...item, source: e.target.value } : item)),
                    )
                  }
                  data-testid={`docker-wizard-mount-source-${idx}`}
                />
                <input
                  type="text"
                  className="hg-input hg-tabular-nums"
                  placeholder="容器路径（如 /config）"
                  aria-label={`第 ${idx + 1} 项容器路径`}
                  value={row.target}
                  disabled={busy}
                  onChange={(e) =>
                    onMountsChange((prev) =>
                      prev.map((item) => (item.id === row.id ? { ...item, target: e.target.value } : item)),
                    )
                  }
                  data-testid={`docker-wizard-mount-target-${idx}`}
                />
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={busy}
                  onClick={() =>
                    onMountsChange((prev) =>
                      prev.map((item) => (item.id === row.id ? { ...item, readOnly: !item.readOnly } : item)),
                    )
                  }
                >
                  {row.readOnly ? '只读 ro' : '读写 rw'}
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                  disabled={busy}
                  onClick={() => onMountsChange((prev) => prev.filter((item) => item.id !== row.id))}
                >
                  移除
                </button>
              </div>
            ))}
          </div>

          <div className="hg-workbench-stack" style={{ gap: 8 }}>
            <div className="hg-wb-toolbar">
              <span className="hg-field-label" style={{ margin: 0 }}>
                环境变量（KEY = VALUE）
              </span>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={busy}
                onClick={() =>
                  onEnvChange((prev) => [...prev, { id: nextRowId('env'), key: '', value: '' }])
                }
                data-testid="docker-wizard-add-env-btn"
              >
                <HyperGlassIcon name="plus" size={13} />
                <span>添加变量</span>
              </button>
            </div>
            {env.map((row, idx) => (
              <div key={row.id} className="hg-docker-wizard-kv-row">
                <input
                  type="text"
                  className="hg-input hg-tabular-nums"
                  placeholder="变量名（如 TZ）"
                  aria-label={`第 ${idx + 1} 项环境变量名`}
                  value={row.key}
                  disabled={busy}
                  onChange={(e) =>
                    onEnvChange((prev) =>
                      prev.map((item) => (item.id === row.id ? { ...item, key: e.target.value } : item)),
                    )
                  }
                  data-testid={`docker-wizard-env-key-${idx}`}
                />
                <input
                  type="text"
                  className="hg-input hg-tabular-nums"
                  placeholder="变量值（如 Asia/Shanghai）"
                  aria-label={`第 ${idx + 1} 项环境变量值`}
                  value={row.value}
                  disabled={busy}
                  onChange={(e) =>
                    onEnvChange((prev) =>
                      prev.map((item) => (item.id === row.id ? { ...item, value: e.target.value } : item)),
                    )
                  }
                  data-testid={`docker-wizard-env-val-${idx}`}
                />
                <button
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                  disabled={busy}
                  onClick={() => onEnvChange((prev) => prev.filter((item) => item.id !== row.id))}
                >
                  移除
                </button>
              </div>
            ))}
          </div>
        </div>
      ) : null}

      {error ? (
        <div className="hg-modal-danger-box" role="alert" data-testid="docker-wizard-error">
          {error}
        </div>
      ) : null}
    </div>
  </HyperGlassModal>
  );
};
