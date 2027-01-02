import { errorResponse, type DemoEndpointHandler, type DemoRequestContext } from './types';
import { handleMiCloudAccountRoutes } from './micloudBackup/accounts';
import {
  buildInitialAccounts,
  buildInitialDirs,
  buildInitialFailedByTask,
  buildInitialNonEmptyDirs,
  buildInitialRuns,
  buildInitialTasks,
  REBUILD_ENTRY_FIXTURE,
} from './micloudBackup/fixtures';
import { advanceRebuild, handleMiCloudRebuildRoutes } from './micloudBackup/rebuild';
import { handleMiCloudRunRoutes } from './micloudBackup/runs';
import { handleMiCloudTaskRoutes } from './micloudBackup/tasks';
import type { MiCloudBackupState, RebuildEntry } from './micloudBackup/types';
import { handleMiCloudVerifyRepairRoutes } from './micloudBackup/verifyRepair';

export class MiCloudBackupMock implements DemoEndpointHandler {
  private readonly state: MiCloudBackupState;

  get tasks() {
    return this.state.tasks;
  }

  get passwordFlows() {
    return this.state.passwordFlows;
  }

  constructor(
    onNotify?: (payload: Record<string, unknown>) => void,
    rebuildEntries: readonly RebuildEntry[] = REBUILD_ENTRY_FIXTURE,
    onRemoveNotice?: (id: string) => void,
  ) {
    this.state = {
      accounts: [],
      tasks: [],
      runs: [],
      runHistoryLimit: 30,
      failedByTask: new Map(),
      verifyReports: new Map(),
      dirs: new Set(),
      nonEmptyDirs: [],
      rebuildJobs: new Map(),
      rebuildReports: new Map(),
      qrFlows: new Map(),
      passwordFlows: new Map(),
      seq: 4,
      rebuildEntries,
      onNotify,
      onRemoveNotice,
    };
    this.reset();
  }

  reset(): void {
    const now = Math.floor(Date.now() / 1000);
    this.state.seq = 4;
    this.state.runHistoryLimit = 30;
    this.state.qrFlows.clear();
    this.state.passwordFlows.clear();
    this.state.rebuildJobs.clear();
    this.state.rebuildReports.clear();
    this.state.dirs = buildInitialDirs();
    this.state.nonEmptyDirs = buildInitialNonEmptyDirs();
    this.state.accounts = buildInitialAccounts(now);
    this.state.tasks = buildInitialTasks(now);
    this.state.failedByTask = buildInitialFailedByTask(now);
    this.state.verifyReports.clear();
    this.state.runs = buildInitialRuns(now);
  }

  async handle(req: DemoRequestContext): Promise<Response> {
    const rebuildRes = await handleMiCloudRebuildRoutes(this.state, req);
    if (rebuildRes) return rebuildRes;

    if (req.method === 'GET' && (req.path === '/api/state' || req.path === '/api/tasks')) {
      advanceRebuild(this.state);
    }

    const res =
      handleMiCloudTaskRoutes(this.state, req, 'normal') ??
      handleMiCloudAccountRoutes(this.state, req) ??
      handleMiCloudVerifyRepairRoutes(this.state, req) ??
      handleMiCloudRunRoutes(this.state, req);
    if (res) return res;

    return errorResponse(`Unsupported micloudbackup endpoint: ${req.method} ${req.path}`, 404);
  }
}
