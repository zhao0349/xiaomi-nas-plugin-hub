import type {
  DockerComposeEngineStatus,
  DockerComposeStackItem,
  DockerContainerItem,
} from '../../../../adapters/dockerctl/frontend/model';
import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import {
  createInitialComposeEngine,
  createInitialComposeStackFiles,
  type DockerComposeStackFile,
} from './fixtures';

export function isSecretEnvKey(key: string): boolean {
  return /(?:PASS(?:WORD)?|SECRET|TOKEN|API_?KEY|PRIVATE_?KEY|ACCESS_?KEY|AUTH|CREDENTIAL)/i.test(key);
}

export function countServicesInYaml(yaml: string): number {
  const lines = yaml.split('\n');
  let inServices = false;
  let count = 0;
  for (const line of lines) {
    if (/^services:\s*$/.test(line)) {
      inServices = true;
      continue;
    }
    if (inServices) {
      if (/^\S/.test(line) && !line.trim().startsWith('#')) {
        break;
      }
      if (/^ {2}[A-Za-z0-9._-]+:\s*$/.test(line)) {
        count += 1;
      }
    }
  }
  return count;
}

export interface DockerComposeContext {
  getContainers: () => DockerContainerItem[];
  setContainers: (next: DockerContainerItem[]) => void;
  notifyOpSucceeded: (title: string, detail: string, testId: string) => void;
}

export class DockerComposeHandler {
  private composeStacks: DockerComposeStackItem[] = [];
  private composeStackFiles: Record<string, DockerComposeStackFile> = {};
  private composeEngine!: DockerComposeEngineStatus;

  reset(nowSec: number, containers: DockerContainerItem[]): void {
    this.composeStackFiles = createInitialComposeStackFiles(nowSec);
    this.composeStacks = this.buildComposeStackSummaries(containers);
    this.composeEngine = createInitialComposeEngine();
  }

  getComposeEngine(): DockerComposeEngineStatus {
    return this.composeEngine;
  }

  buildComposeStackSummaries(containers: DockerContainerItem[]): DockerComposeStackItem[] {
    return Object.entries(this.composeStackFiles)
      .sort((a, b) => b[1].updatedAt - a[1].updatedAt)
      .map(([name, meta]) => {
        const linked = containers.filter((c) => c.composeProject === name);
        const runningCount = linked.filter(
          (c) => c.state === 'running' || c.state === 'restarting',
        ).length;
        const totalCount = linked.length;
        const status: DockerComposeStackItem['status'] =
          totalCount === 0
            ? 'empty'
            : runningCount === totalCount
              ? 'running'
              : runningCount > 0
                ? 'partial'
                : 'stopped';
        const envCount = Object.keys(meta.env).length;
        return {
          name,
          updatedAt: meta.updatedAt,
          status,
          serviceCount: countServicesInYaml(meta.yaml),
          runningCount,
          totalCount,
          hasEnv: envCount > 0,
          envCount,
          containers: linked.map((c) => ({
            id: c.id,
            name: c.name,
            image: c.image,
            state: c.state,
            statusText: c.statusText,
            ports: c.ports,
          })),
        };
      });
  }

  refreshComposeStacks(containers: DockerContainerItem[]): DockerComposeStackItem[] {
    this.composeStacks = this.buildComposeStackSummaries(containers);
    return this.composeStacks;
  }

  handle(req: DemoRequestContext, ctx: DockerComposeContext): Response | null {
    const p = req.path;

    if (p === '/api/compose/engine' && req.method === 'GET') {
      return jsonResponse({ ok: true, composeEngine: this.composeEngine });
    }
    if (p === '/api/compose/stack' && req.method === 'GET') {
      const name = String(req.searchParams.get('name') ?? '').trim().toLowerCase();
      const revealRaw = String(req.searchParams.get('reveal') ?? '').trim().toLowerCase();
      const reveal = revealRaw === '1' || revealRaw === 'true';
      const stack = this.composeStackFiles[name];
      if (!stack) {
        return errorResponse(`未找到编排栈 ${name}`, 404, { errorCode: 'COMPOSE_STACK_NOT_FOUND' });
      }
      const envEntries = Object.entries(stack.env).map(([key, value]) => {
        const secret = isSecretEnvKey(key);
        const masked = secret && !reveal;
        return {
          key,
          value: masked ? '' : value,
          secret,
          masked,
        };
      });
      const summary = this.buildComposeStackSummaries(ctx.getContainers()).find((s) => s.name === name);
      return jsonResponse({
        ok: true,
        stack: summary ?? { name, updatedAt: stack.updatedAt },
        yaml: stack.yaml,
        hasSourceYaml: true,
        env: envEntries,
        envRevealed: reveal,
        pendingUpdate: false,
        candidateYaml: undefined,
      });
    }
    if (p === '/api/compose/up' && req.method === 'POST') {
      const body = req.bodyJson<{
        stackName?: string;
        yaml?: string;
        env?:
          | Record<string, string>
          | Array<{ key?: string; value?: string; keepExisting?: boolean }>;
      }>();
      const stackName = String(body.stackName || 'media-stack').trim().toLowerCase();
      const existing = this.composeStackFiles[stackName];
      const nextEnv: Record<string, string> = {};
      if (Array.isArray(body.env)) {
        for (const item of body.env) {
          const k = String(item.key ?? '').trim();
          if (!k) continue;
          if (item.keepExisting && existing && Object.prototype.hasOwnProperty.call(existing.env, k)) {
            nextEnv[k] = existing.env[k];
          } else {
            nextEnv[k] = String(item.value ?? '');
          }
        }
      } else if (body.env && typeof body.env === 'object') {
        for (const [k, v] of Object.entries(body.env)) {
          if (k.trim()) nextEnv[k.trim()] = String(v ?? '');
        }
      } else if (existing) {
        Object.assign(nextEnv, existing.env);
      }
      const nextYaml = String(body.yaml ?? existing?.yaml ?? 'services:\n  app:\n    image: nginx:alpine\n');
      this.composeStackFiles[stackName] = {
        yaml: nextYaml,
        env: nextEnv,
        updatedAt: Math.floor(Date.now() / 1000),
      };
      const containers = ctx.getContainers();
      const existingStackContainers = containers.filter((c) => c.composeProject === stackName);
      if (existingStackContainers.length > 0) {
        for (const c of existingStackContainers) {
          c.state = 'running';
          c.statusText = '运行中 · 刚刚部署';
          c.cpuPercent = c.cpuPercent || 3.2;
        }
      } else {
        const serviceNames: string[] = [];
        let inServices = false;
        for (const line of nextYaml.split('\n')) {
          if (/^services:\s*$/.test(line)) {
            inServices = true;
            continue;
          }
          if (inServices) {
            if (/^\S/.test(line) && !line.trim().startsWith('#')) {
              break;
            }
            const m = /^ {2}([A-Za-z0-9._-]+):\s*$/.exec(line);
            if (m) {
              serviceNames.push(m[1]);
            }
          }
        }
        const servicesToCreate = serviceNames.length > 0 ? serviceNames : ['app'];
        for (const svc of servicesToCreate) {
          const imageMatch = nextYaml.match(new RegExp(`${svc}:[\\s\\S]*?image:\\s*([^\\s#]+)`));
          containers.push({
            id: `c-${stackName}-${svc}`,
            name: `${stackName}-${svc}-1`,
            image: imageMatch?.[1] || 'nginx:alpine',
            state: 'running',
            statusText: '运行中 · 刚刚部署',
            ports: '无端口映射',
            cpuPercent: 2.1,
            memoryText: '96 MB',
            restartPolicy: 'unless-stopped',
            composeProject: stackName,
          });
        }
      }
      this.composeStacks = this.buildComposeStackSummaries(containers);
      ctx.notifyOpSucceeded(
        `部署 Compose 栈 ${stackName}`,
        `已验证并部署 Compose 编排栈：${stackName}`,
        'docker-compose-up-operation-card',
      );
      return jsonResponse({ ok: true, accepted: false, stackName, composeStacks: this.composeStacks });
    }
    if (p === '/api/compose/action' && req.method === 'POST') {
      const body = req.bodyJson<{ stackName?: string; action?: string }>();
      const stackName = String(body.stackName ?? '').trim().toLowerCase();
      const action = String(body.action ?? '').trim().toLowerCase();
      if (!this.composeStackFiles[stackName]) {
        return errorResponse(`未找到编排栈 ${stackName}`, 404, { errorCode: 'COMPOSE_STACK_NOT_FOUND' });
      }
      if (action !== 'start' && action !== 'stop' && action !== 'restart') {
        return errorResponse('不支持的 Compose 操作', 400, { errorCode: 'INVALID_COMPOSE_ACTION' });
      }
      const containers = ctx.getContainers();
      for (const c of containers) {
        if (c.composeProject === stackName) {
          const isRunning = action === 'start' || action === 'restart';
          c.state = isRunning ? 'running' : 'exited';
          c.statusText =
            action === 'restart'
              ? '运行中 · 刚刚重启'
              : isRunning
                ? '运行中 · 刚刚启动'
                : '已停止 · 刚刚停止';
          c.cpuPercent = isRunning ? 4.2 : 0;
        }
      }
      this.composeStacks = this.buildComposeStackSummaries(containers);
      return jsonResponse({
        ok: true,
        stackName,
        action,
        composeStacks: this.composeStacks,
        containers,
      });
    }
    if (p === '/api/compose/pull' && req.method === 'POST') {
      const body = req.bodyJson<{ stackName?: string }>();
      const stackName = String(body.stackName ?? '').trim().toLowerCase();
      if (!this.composeStackFiles[stackName]) {
        return errorResponse(`未找到编排栈 ${stackName}`, 404, { errorCode: 'COMPOSE_STACK_NOT_FOUND' });
      }
      const containers = ctx.getContainers();
      for (const c of containers) {
        if (c.composeProject === stackName) {
          c.state = 'running';
          c.statusText = '运行中 · 已拉取最新镜像并重建';
        }
      }
      this.composeStackFiles[stackName].updatedAt = Math.floor(Date.now() / 1000);
      this.composeStacks = this.buildComposeStackSummaries(containers);
      ctx.notifyOpSucceeded(
        `拉取并更新 Compose 栈 ${stackName}`,
        `已拉取镜像并安全重建 Compose 编排栈：${stackName}`,
        'docker-compose-pull-operation-card',
      );
      return jsonResponse({ ok: true, accepted: false, stackName, composeStacks: this.composeStacks });
    }
    if (p === '/api/compose/down' && req.method === 'POST') {
      const body = req.bodyJson<{ stackName?: string; removeConfig?: boolean }>();
      const stackName = String(body.stackName ?? '').trim().toLowerCase();
      if (!this.composeStackFiles[stackName]) {
        return errorResponse(`未找到编排栈 ${stackName}`, 404, { errorCode: 'COMPOSE_STACK_NOT_FOUND' });
      }
      const nextContainers = ctx.getContainers().filter((c) => c.composeProject !== stackName);
      ctx.setContainers(nextContainers);
      if (body.removeConfig) {
        delete this.composeStackFiles[stackName];
      }
      this.composeStacks = this.buildComposeStackSummaries(nextContainers);
      ctx.notifyOpSucceeded(
        `清理 Compose 栈 ${stackName}`,
        `已移除 Compose 编排栈 ${stackName} 的容器与网络（持久化数据卷已保留）`,
        'docker-compose-down-operation-card',
      );
      return jsonResponse({
        ok: true,
        accepted: false,
        stackName,
        removedConfig: Boolean(body.removeConfig),
        composeStacks: this.composeStacks,
      });
    }
    if (p === '/api/compose/engine/install' && req.method === 'POST') {
      this.composeEngine = {
        ...this.composeEngine,
        available: true,
        source: 'managed_binary',
        managedInstalled: true,
        canUninstallManaged: true,
      };
      ctx.notifyOpSucceeded(
        '安装受管 Compose 引擎',
        '已完成受管 Compose 引擎安装与校验',
        'docker-compose-engine-operation-card',
      );
      return jsonResponse({ ok: true, accepted: false, composeEngine: this.composeEngine });
    }
    if (p === '/api/compose/engine/uninstall' && req.method === 'POST') {
      this.composeEngine = {
        ...this.composeEngine,
        available: false,
        source: 'missing',
        managedInstalled: false,
        canUninstallManaged: false,
      };
      return jsonResponse({ ok: true, composeEngine: this.composeEngine });
    }

    return null;
  }
}
