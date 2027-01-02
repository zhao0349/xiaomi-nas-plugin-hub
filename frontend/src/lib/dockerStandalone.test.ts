import test from 'node:test';
import assert from 'node:assert/strict';
import {
  normalizeDockerOverviewPayload,
  parseHostPrivilegeConfirmPayload,
} from './pluginWorkbenches';
import {
  createDockerWizardFileImportController,
  formatDockerCpuLimit,
  formatDockerMemoryLimit,
  normalizeDockerContainerConfigSpec,
  parseImportedDockerContainerConfigJson,
  validateDockerResourceLimitInput,
  validateDockerWizardBasicStep,
  type DockerWizardFileReaderLike,
} from './dockerStandalone';

test('Docker single-container resource limits, JSON config import/export, and overview normalization', () => {
  assert.equal(formatDockerCpuLimit(0), '不限');
  assert.equal(formatDockerCpuLimit(2), '2 核');
  assert.equal(formatDockerCpuLimit(1.5), '1.5 核');
  assert.equal(formatDockerMemoryLimit(0), '不限');
  assert.equal(formatDockerMemoryLimit(512 * 1024 * 1024), '512 MiB');
  assert.equal(formatDockerMemoryLimit(2 * 1024 * 1024 * 1024), '2 GiB');

  assert.deepEqual(validateDockerResourceLimitInput('', ''), {
    ok: true,
    cpuLimitCores: 0,
    memoryLimitBytes: 0,
  });
  assert.deepEqual(validateDockerResourceLimitInput('2.5', '1024'), {
    ok: true,
    cpuLimitCores: 2.5,
    memoryLimitBytes: 1024 * 1024 * 1024,
  });
  assert.equal(validateDockerResourceLimitInput('-1', '').ok, false);
  assert.equal(validateDockerResourceLimitInput('0.01', '').ok, false);
  const lowMem = validateDockerResourceLimitInput('', '8');
  assert.equal(lowMem.ok, false);
  assert.match(lowMem.error, /16/);
  assert.match(lowMem.error, /1048576/);
  const highMem = validateDockerResourceLimitInput('', '1048577');
  assert.equal(highMem.ok, false);
  assert.match(highMem.error, /16/);
  assert.match(highMem.error, /1048576/);

  assert.deepEqual(
    validateDockerWizardBasicStep({ name: '  ', image: 'nginx:alpine', cpuInput: '', memoryMibInput: '' }),
    { ok: false, error: '请填写容器名称' },
  );
  assert.deepEqual(
    validateDockerWizardBasicStep({ name: 'web-a', image: '   ', cpuInput: '', memoryMibInput: '' }),
    { ok: false, error: '请填写目标镜像名称与标签' },
  );
  assert.equal(
    validateDockerWizardBasicStep({ name: 'web-a', image: 'nginx:alpine', cpuInput: '', memoryMibInput: '1048577' }).ok,
    false,
  );
  assert.deepEqual(
    validateDockerWizardBasicStep({ name: ' web-a ', image: ' nginx:alpine ', cpuInput: '1.5', memoryMibInput: '512' }),
    {
      ok: true,
      trimmedName: 'web-a',
      trimmedImage: 'nginx:alpine',
      cpuLimitCores: 1.5,
      memoryLimitBytes: 512 * 1024 * 1024,
    },
  );

  const normalized = normalizeDockerContainerConfigSpec({
    name: 'demo-web',
    image: 'nginx:alpine',
    restartPolicy: 'unless-stopped',
    network: 'bridge',
    ports: [{ hostPort: 8080, containerPort: 80, protocol: 'tcp' }],
    mounts: [{ type: 'bind', source: '/nas/pool0/owner/data/web', target: '/usr/share/nginx/html', readOnly: true }],
    env: [{ key: 'TZ', value: 'Asia/Shanghai' }],
    cpuLimitCores: 2,
    memoryLimitBytes: 512 * 1024 * 1024,
  });
  assert.ok(normalized);
  assert.equal(normalized.name, 'demo-web');
  assert.equal(normalized.ports.length, 1);
  assert.equal(normalized.mounts.length, 1);

  const parsed = parseImportedDockerContainerConfigJson(JSON.stringify({ config: normalized }));
  assert.equal(parsed.ok, true);
  assert.equal(parsed.config?.image, 'nginx:alpine');
  assert.equal(parseImportedDockerContainerConfigJson('{not json').ok, false);

  const overview = normalizeDockerOverviewPayload({
    containers: [
      {
        id: 'c1',
        name: 'jellyfin-hw',
        image: 'jellyfin/jellyfin:10.9.11',
        state: 'running',
        statusText: 'Up',
        ports: '8096->8096/tcp',
        cpuPercent: 5,
        memoryText: '256 MB',
        cpuLimitCores: 2,
        memoryLimitBytes: 1024 * 1024 * 1024,
        restartPolicy: 'unless-stopped',
      },
    ],
  });
  assert.ok(overview);
  assert.equal(overview.containers[0].cpuLimitCores, 2);
  assert.equal(overview.containers[0].memoryLimitBytes, 1024 * 1024 * 1024);

  const hpCreate = parseHostPrivilegeConfirmPayload(
    {
      errorCode: 'HOST_PRIVILEGE_CONFIRM_REQUIRED',
      actionKind: 'container_create',
      containerName: 'priv-app',
      findings: [{ code: 'PRIVILEGED', severity: 'high', title: '特权模式', detail: 'privileged: true' }],
    },
    'container_create',
  );
  assert.ok(hpCreate);
  assert.equal(hpCreate.actionKind, 'container_create');
  assert.equal(hpCreate.containerName, 'priv-app');
});

function createSyntheticFileReaderPool() {
  const readers: Array<
    DockerWizardFileReaderLike & {
      aborted: boolean;
      triggerLoad: (text: string) => void;
      triggerError: () => void;
    }
  > = [];
  const createReader = () => {
    const synthetic: DockerWizardFileReaderLike & {
      aborted: boolean;
      triggerLoad: (text: string) => void;
      triggerError: () => void;
    } = {
      result: null,
      onload: null,
      onerror: null,
      onabort: null,
      aborted: false,
      abort() {
        this.aborted = true;
        this.onabort?.({} as ProgressEvent<FileReader>);
      },
      readAsText() {
        // Deferred synthetic read completed by test driver.
      },
      triggerLoad(text: string) {
        this.result = text;
        this.onload?.({} as ProgressEvent<FileReader>);
      },
      triggerError() {
        this.onerror?.({} as ProgressEvent<FileReader>);
      },
    };
    readers.push(synthetic);
    return synthetic;
  };
  return { readers, createReader };
}

test('Docker wizard FileReader import prevents A->B cross-session draft pollution', () => {
  const { readers, createReader } = createSyntheticFileReaderPool();
  const controller = createDockerWizardFileImportController(createReader);

  const form = {
    name: 'target-a',
    image: 'nginx:1.25',
    step: 'storage' as 'basic' | 'network' | 'storage',
    error: null as string | null,
    statusNotice: null as string | null,
  };

  controller.beginSession();
  controller.readFile(new Blob(['{}']), {
    onSuccess: (cfg) => {
      form.name = cfg.name;
      form.image = cfg.image;
      form.step = 'basic';
      form.error = null;
      form.statusNotice = `已导入容器 JSON 配置（镜像：${cfg.image}），请核对后提交`;
    },
    onError: (err) => {
      form.error = err;
    },
  });
  assert.equal(readers.length, 1);

  controller.invalidateSession();
  assert.equal(readers[0].aborted, true);
  controller.beginSession();
  form.name = 'target-b';
  form.image = 'redis:7-alpine';
  form.step = 'basic';
  form.error = null;
  form.statusNotice = null;

  readers[0].triggerLoad(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'stale-a', image: 'alpine:3.19' }),
  );
  assert.equal(form.name, 'target-b');
  assert.equal(form.image, 'redis:7-alpine');
  assert.equal(form.error, null);
  assert.equal(form.statusNotice, null);

  readers[0].triggerError();
  assert.equal(form.name, 'target-b');
  assert.equal(form.error, null);
  assert.equal(form.statusNotice, null);
});

test('Docker wizard FileReader import ignores out-of-order completion and pasted-JSON override', () => {
  const { readers, createReader } = createSyntheticFileReaderPool();
  const controller = createDockerWizardFileImportController(createReader);

  const form = {
    name: '',
    image: '',
    step: 'storage' as 'basic' | 'network' | 'storage',
    error: null as string | null,
    statusNotice: null as string | null,
  };
  const callbacks = {
    onSuccess: (cfg: { name: string; image: string }) => {
      form.name = cfg.name;
      form.image = cfg.image;
      form.step = 'basic';
      form.error = null;
      form.statusNotice = `已导入容器 JSON 配置（镜像：${cfg.image}），请核对后提交`;
    },
    onError: (err: string) => {
      form.error = err;
    },
  };

  controller.beginSession();
  controller.readFile(new Blob(['{}']), callbacks);
  controller.readFile(new Blob(['{}']), callbacks);
  assert.equal(readers.length, 2);
  assert.equal(readers[0].aborted, true);
  assert.equal(readers[1].aborted, false);

  readers[1].triggerLoad(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'newer-app', image: 'nginx:1.27' }),
  );
  assert.equal(form.name, 'newer-app');
  assert.equal(form.image, 'nginx:1.27');
  assert.equal(form.step, 'basic');
  assert.match(form.statusNotice ?? '', /nginx:1\.27/);

  readers[0].triggerLoad(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'older-app', image: 'busybox:latest' }),
  );
  assert.equal(form.name, 'newer-app');
  assert.equal(form.image, 'nginx:1.27');
  assert.equal(form.error, null);
  assert.match(form.statusNotice ?? '', /nginx:1\.27/);

  readers[0].triggerError();
  assert.equal(form.error, null);

  controller.readFile(new Blob(['{}']), callbacks);
  controller.cancelPendingRead();
  assert.equal(readers[2].aborted, true);
  form.name = 'pasted-app';
  form.image = 'caddy:2';
  readers[2].triggerLoad(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'late-file', image: 'httpd:2' }),
  );
  assert.equal(form.name, 'pasted-app');
  assert.equal(form.image, 'caddy:2');
});

test('Docker wizard import blocks paste and file import while busy without mutating visible draft', () => {
  const { readers, createReader } = createSyntheticFileReaderPool();
  const controller = createDockerWizardFileImportController(createReader);

  const form = {
    name: 'submitting-app',
    image: 'nginx:1.25',
    step: 'storage' as 'basic' | 'network' | 'storage',
    error: null as string | null,
    statusNotice: null as string | null,
  };
  const callbacks = {
    onSuccess: (cfg: { name: string; image: string }) => {
      form.name = cfg.name;
      form.image = cfg.image;
      form.step = 'basic';
      form.error = null;
      form.statusNotice = `已导入容器 JSON 配置（镜像：${cfg.image}），请核对后提交`;
    },
    onError: (err: string) => {
      form.error = err;
    },
  };

  controller.beginSession();
  const staleBusy = controller.isBusy();
  assert.equal(staleBusy, false);

  controller.setBusy(true);
  assert.equal(controller.isBusy(), true);

  const validPasteApplied = controller.importJsonText(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'hijack-app', image: 'alpine:3.19' }),
    callbacks,
  );
  assert.equal(validPasteApplied, false);
  assert.equal(form.name, 'submitting-app');
  assert.equal(form.image, 'nginx:1.25');
  assert.equal(form.step, 'storage');
  assert.equal(form.error, null);
  assert.equal(form.statusNotice, null);

  const invalidPasteApplied = controller.importJsonText('{not-json', callbacks);
  assert.equal(invalidPasteApplied, false);
  assert.equal(form.error, null);

  const fileStarted = controller.readFile(new Blob(['{}']), callbacks);
  assert.equal(fileStarted, false);
  assert.equal(readers.length, 0);

  controller.setBusy(false);
  const afterBusyApplied = controller.importJsonText(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'after-busy-app', image: 'redis:7-alpine' }),
    callbacks,
  );
  assert.equal(afterBusyApplied, true);
  assert.equal(form.name, 'after-busy-app');
  assert.equal(form.image, 'redis:7-alpine');
  assert.equal(form.step, 'basic');
  assert.match(form.statusNotice ?? '', /redis:7-alpine/);
});

test('Docker wizard submit cancels in-flight FileReader started before busy so it cannot mutate draft or return to basic', () => {
  const { readers, createReader } = createSyntheticFileReaderPool();
  const controller = createDockerWizardFileImportController(createReader);

  const form = {
    name: 'submitting-app',
    image: 'nginx:1.25',
    step: 'storage' as 'basic' | 'network' | 'storage',
    error: null as string | null,
    statusNotice: null as string | null,
  };

  controller.beginSession();
  const started = controller.readFile(new Blob(['{}']), {
    onSuccess: (cfg) => {
      form.name = cfg.name;
      form.image = cfg.image;
      form.step = 'basic';
      form.error = null;
      form.statusNotice = `已导入容器 JSON 配置（镜像：${cfg.image}），请核对后提交`;
    },
    onError: (err) => {
      form.error = err;
    },
  });
  assert.equal(started, true);
  assert.equal(readers.length, 1);
  assert.equal(readers[0].aborted, false);

  controller.setBusy(true);
  assert.equal(readers[0].aborted, true);

  readers[0].triggerLoad(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'late-inflight', image: 'httpd:2' }),
  );
  assert.equal(form.name, 'submitting-app');
  assert.equal(form.image, 'nginx:1.25');
  assert.equal(form.step, 'storage');
  assert.equal(form.error, null);
  assert.equal(form.statusNotice, null);

  readers[0].triggerError();
  assert.equal(form.error, null);
  assert.equal(form.step, 'storage');

  controller.setBusy(false);
  readers[0].triggerLoad(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'late-after-busy', image: 'caddy:2' }),
  );
  assert.equal(form.name, 'submitting-app');
  assert.equal(form.image, 'nginx:1.25');
  assert.equal(form.step, 'storage');
  assert.equal(form.statusNotice, null);

  const nextStarted = controller.readFile(new Blob(['{}']), {
    onSuccess: (cfg) => {
      form.name = cfg.name;
      form.image = cfg.image;
      form.step = 'basic';
      form.error = null;
      form.statusNotice = `已导入容器 JSON 配置（镜像：${cfg.image}），请核对后提交`;
    },
    onError: (err) => {
      form.error = err;
    },
  });
  assert.equal(nextStarted, true);
  assert.equal(readers.length, 2);
  readers[1].triggerLoad(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'fresh-import', image: 'postgres:16-alpine' }),
  );
  assert.equal(form.name, 'fresh-import');
  assert.equal(form.image, 'postgres:16-alpine');
  assert.equal(form.step, 'basic');
  assert.match(form.statusNotice ?? '', /postgres:16-alpine/);
});
