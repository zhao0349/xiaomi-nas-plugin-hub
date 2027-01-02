import React from 'react';
import { HyperGlassNumberInput } from '../../components/HyperGlassNumberInput';
import type { DockerContainerItem } from '../../lib/pluginWorkbenches';
import { DOCKER_MAX_MEMORY_LIMIT_MIB } from '../../lib/dockerStandalone';

interface DockerResourceLimitsPopoverProps {
  container: DockerContainerItem;
  cpuInput: string;
  memMibInput: string;
  error: string | null;
  saving: boolean;
  onCpuChange: (value: string) => void;
  onMemMibChange: (value: string) => void;
  onCancel: () => void;
  onSave: (container: DockerContainerItem) => void;
}

export const DockerResourceLimitsPopover: React.FC<DockerResourceLimitsPopoverProps> = ({
  container,
  cpuInput,
  memMibInput,
  error,
  saving,
  onCpuChange,
  onMemMibChange,
  onCancel,
  onSave,
}) => (
  <div
    className="hg-docker-limits-popover"
    role="region"
    aria-label={`设置 ${container.name} 实时资源限制`}
    data-testid={`docker-limits-popover-${container.name}`}
  >
    <div className="hg-docker-limits-popover-head">
      <strong>实时资源限制（{container.name}）</strong>
      <span className="hg-field-hint" style={{ margin: 0 }}>
        通过 <code>docker update</code> 热生效，无需重启容器；留空或填 0 表示取消限制
      </span>
    </div>
    <div className="hg-docker-limits-fields">
      <div>
        <label className="hg-field-label" htmlFor={`docker-limit-cpu-input-${container.id}`}>
          CPU 上限（核数，如 0.5 / 1 / 2）
        </label>
        <HyperGlassNumberInput
          id={`docker-limit-cpu-input-${container.id}`}
          min={0}
          max={128}
          step={0.25}
          stepperLabel="CPU 上限"
          inputClassName="hg-tabular-nums"
          placeholder="0 表示不限制"
          value={cpuInput}
          disabled={saving}
          onChange={onCpuChange}
          data-testid={`docker-limit-cpu-input-${container.name}`}
        />
      </div>
      <div>
        <label className="hg-field-label" htmlFor={`docker-limit-mem-input-${container.id}`}>
          内存上限（MiB，16–{DOCKER_MAX_MEMORY_LIMIT_MIB}）
        </label>
        <HyperGlassNumberInput
          id={`docker-limit-mem-input-${container.id}`}
          min={0}
          max={DOCKER_MAX_MEMORY_LIMIT_MIB}
          step={64}
          stepperLabel="内存上限"
          inputClassName="hg-tabular-nums"
          placeholder="0 表示不限制"
          value={memMibInput}
          disabled={saving}
          onChange={onMemMibChange}
          data-testid={`docker-limit-mem-input-${container.name}`}
        />
      </div>
    </div>
    <div className="hg-docker-limits-presets">
      <span className="hg-field-hint" style={{ margin: 0 }}>
        常用内存档位：
      </span>
      {[256, 512, 1024, 2048, 0].map((mib) => (
        <button
          key={mib}
          type="button"
          className="hg-btn hg-btn-sm"
          disabled={saving}
          onClick={() => onMemMibChange(mib === 0 ? '' : String(mib))}
        >
          {mib === 0 ? '不限' : mib >= 1024 ? `${mib / 1024} GiB` : `${mib} MiB`}
        </button>
      ))}
    </div>
    {error ? (
      <div className="hg-modal-danger-box" role="alert">
        {error}
      </div>
    ) : null}
    <div className="hg-wb-actions" style={{ justifyContent: 'flex-end' }}>
      <button type="button" className="hg-btn hg-btn-sm" disabled={saving} onClick={onCancel}>
        取消
      </button>
      <button
        type="button"
        className="hg-btn hg-btn-sm hg-btn-primary"
        disabled={saving}
        onClick={() => onSave(container)}
        data-testid={`docker-limits-save-btn-${container.name}`}
      >
        <span>{saving ? '正在应用…' : '应用实时限制'}</span>
      </button>
    </div>
  </div>
);
