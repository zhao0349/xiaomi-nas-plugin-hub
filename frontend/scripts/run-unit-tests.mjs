import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
export const repoRoot = path.resolve(__dirname, '..', '..');

function collectTestFiles(dir, baseDir, results = []) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const fullPath = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      collectTestFiles(fullPath, baseDir, results);
    } else if (entry.isFile() && entry.name.endsWith('.test.ts')) {
      const posixRelPath = path.relative(baseDir, fullPath).split(path.sep).join('/');
      results.push(posixRelPath);
    }
  }
  return results;
}

export function discoverAdapterFrontendDirs(baseDir = repoRoot) {
  const adaptersDir = path.join(baseDir, 'adapters');
  if (!fs.existsSync(adaptersDir)) {
    return [];
  }
  const dirs = [];
  for (const entry of fs.readdirSync(adaptersDir, { withFileTypes: true })) {
    if (!entry.isDirectory()) {
      continue;
    }
    const frontendDir = path.join(adaptersDir, entry.name, 'frontend');
    if (fs.existsSync(frontendDir) && fs.statSync(frontendDir).isDirectory()) {
      dirs.push(frontendDir);
    }
  }
  return dirs.sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
}

export function discoverFrontendUnitTestRoots(baseDir = repoRoot) {
  return [path.join(baseDir, 'frontend', 'src'), ...discoverAdapterFrontendDirs(baseDir)];
}

export function discoverTestFiles(rootDirs, baseDir = repoRoot) {
  const roots = Array.isArray(rootDirs) ? rootDirs : [rootDirs];
  const discovered = new Set();
  for (const rootDir of roots) {
    if (!rootDir || !fs.existsSync(rootDir)) {
      continue;
    }
    for (const relPath of collectTestFiles(rootDir, baseDir)) {
      discovered.add(relPath);
    }
  }
  return [...discovered].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
}

function resolveTsxCli() {
  const require = createRequire(import.meta.url);
  return require.resolve('tsx/cli');
}

export function runDiscoveredTsxTests({
  rootDir,
  rootDirs,
  baseDir = repoRoot,
  emptyMessage,
  signalLabel,
  rawArgs = process.argv.slice(2),
}) {
  const testFiles = discoverTestFiles(rootDirs ?? rootDir, baseDir);

  if (testFiles.length === 0) {
    console.error(emptyMessage);
    process.exit(1);
  }

  if (rawArgs.includes('--list')) {
    console.log(testFiles.join('\n'));
    return;
  }

  let tsxCliPath;
  try {
    tsxCliPath = resolveTsxCli();
  } catch (err) {
    console.error(`Failed to resolve local tsx CLI: ${err instanceof Error ? err.message : String(err)}`);
    process.exit(1);
  }

  const cssLoaderPath = path.join(__dirname, 'ignore-css-loader.mjs');
  const result = spawnSync(
    process.execPath,
    [tsxCliPath, '--import', cssLoaderPath, '--test', ...rawArgs, ...testFiles],
    {
      cwd: baseDir,
      stdio: 'inherit',
    },
  );

  if (result.error) {
    console.error(result.error);
    process.exit(1);
  }
  if (result.signal) {
    console.error(`${signalLabel} terminated by signal ${result.signal}.`);
    process.exit(1);
  }
  process.exit(result.status ?? 1);
}

if (process.argv[1] && path.resolve(process.argv[1]) === __filename) {
  runDiscoveredTsxTests({
    rootDirs: discoverFrontendUnitTestRoots(repoRoot),
    emptyMessage: 'No frontend unit test files (*.test.ts) found under frontend/src or adapters/*/frontend.',
    signalLabel: 'Frontend unit test runner',
  });
}
