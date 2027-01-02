import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '..', '..');
const frontendSrcDir = path.join(repoRoot, 'frontend', 'src');

function collectTestFiles(dir, results = []) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const fullPath = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      collectTestFiles(fullPath, results);
    } else if (entry.isFile() && entry.name.endsWith('.test.ts')) {
      const posixRelPath = path.relative(repoRoot, fullPath).split(path.sep).join('/');
      results.push(posixRelPath);
    }
  }
  return results;
}

function discoverTestFiles() {
  if (!fs.existsSync(frontendSrcDir)) {
    return [];
  }
  return collectTestFiles(frontendSrcDir).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
}

function resolveTsxCli() {
  const require = createRequire(import.meta.url);
  return require.resolve('tsx/cli');
}

function main() {
  const rawArgs = process.argv.slice(2);
  const testFiles = discoverTestFiles();

  if (testFiles.length === 0) {
    console.error('No frontend unit test files (*.test.ts) found under frontend/src.');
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
      cwd: repoRoot,
      stdio: 'inherit',
    },
  );

  if (result.error) {
    console.error(result.error);
    process.exit(1);
  }
  if (result.signal) {
    console.error(`Frontend unit test runner terminated by signal ${result.signal}.`);
    process.exit(1);
  }
  process.exit(result.status ?? 1);
}

main();
