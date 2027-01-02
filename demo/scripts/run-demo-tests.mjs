import path from 'node:path';
import { repoRoot, runDiscoveredTsxTests } from '../../frontend/scripts/run-unit-tests.mjs';

runDiscoveredTsxTests({
  rootDir: path.join(repoRoot, 'demo', 'tests'),
  emptyMessage: 'No demo test files (*.test.ts) found under demo/tests.',
  signalLabel: 'Demo test runner',
});
