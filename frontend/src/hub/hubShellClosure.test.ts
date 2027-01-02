import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

test('Hub shell entry and extracted hub modules stay isolated from standalone workbenches and preserve LAN logout wiring', () => {
  const curDir = path.dirname(fileURLToPath(import.meta.url));
  const appSrc = fs.readFileSync(path.resolve(curDir, '../App.tsx'), 'utf8');
  const mainSrc = fs.readFileSync(path.resolve(curDir, '../main.tsx'), 'utf8');
  const hubModuleFiles = fs
    .readdirSync(curDir)
    .filter((name) => (name.endsWith('.ts') || name.endsWith('.tsx')) && !name.endsWith('.test.ts'))
    .map((name) => fs.readFileSync(path.resolve(curDir, name), 'utf8'));

  for (const src of [mainSrc, appSrc, ...hubModuleFiles]) {
    assert.ok(!src.includes('DeviceManagerApp') && !src.includes('/workbenches/'));
  }

  const topbarSrc = fs.readFileSync(path.resolve(curDir, 'HubTopbar.tsx'), 'utf8');
  const authSrc = fs.readFileSync(path.resolve(curDir, 'useHubAuth.ts'), 'utf8');
  assert.ok(topbarSrc.includes('id="lanLogoutBtn"') && authSrc.includes("hubUrl('api/auth/logout')"));
});
