import fs from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const ts = require('typescript');

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
export const repoRoot = path.resolve(__dirname, '..', '..');

const PROHIBITED_ARIA_LABEL_TAGS = new Set([
  'div',
  'span',
  'p',
  'pre',
  'time',
  'code',
  'strong',
  'em',
]);

const PROHIBITED_ARIA_LABEL_ATTRS = new Set(['aria-label', 'aria-labelledby']);

function collectTsxFiles(dir, results = []) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const fullPath = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      collectTsxFiles(fullPath, results);
    } else if (entry.isFile() && entry.name.endsWith('.tsx')) {
      results.push(fullPath);
    }
  }
  return results;
}

function getJsxAttributeName(attr, sourceFile) {
  if (ts.isIdentifier(attr.name)) {
    return attr.name.text;
  }
  return attr.name.getText(sourceFile);
}

export function discoverAriaScanRoots(baseDir = repoRoot) {
  const roots = [];
  const frontendSrcDir = path.join(baseDir, 'frontend', 'src');
  if (fs.existsSync(frontendSrcDir) && fs.statSync(frontendSrcDir).isDirectory()) {
    roots.push(frontendSrcDir);
  }
  const adaptersDir = path.join(baseDir, 'adapters');
  if (fs.existsSync(adaptersDir) && fs.statSync(adaptersDir).isDirectory()) {
    for (const entry of fs.readdirSync(adaptersDir, { withFileTypes: true })) {
      if (!entry.isDirectory()) {
        continue;
      }
      const adapterFrontendDir = path.join(adaptersDir, entry.name, 'frontend');
      if (fs.existsSync(adapterFrontendDir) && fs.statSync(adapterFrontendDir).isDirectory()) {
        roots.push(adapterFrontendDir);
      }
    }
  }
  return roots.sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
}

export function findProhibitedAriaLabelViolations(sourceText, fileName = 'input.tsx') {
  const sourceFile = ts.createSourceFile(
    fileName,
    sourceText,
    ts.ScriptTarget.Latest,
    true,
    ts.ScriptKind.TSX,
  );
  const violations = [];

  function visit(node) {
    if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {
      if (ts.isIdentifier(node.tagName) && PROHIBITED_ARIA_LABEL_TAGS.has(node.tagName.text)) {
        let hasProhibitedAriaLabel = false;
        let hasRole = false;
        for (const prop of node.attributes.properties) {
          if (!ts.isJsxAttribute(prop)) continue;
          const attrName = getJsxAttributeName(prop, sourceFile);
          if (PROHIBITED_ARIA_LABEL_ATTRS.has(attrName)) {
            hasProhibitedAriaLabel = true;
          } else if (attrName === 'role') {
            hasRole = true;
          }
        }
        if (hasProhibitedAriaLabel && !hasRole) {
          const { line } = sourceFile.getLineAndCharacterOfPosition(node.getStart(sourceFile));
          violations.push({
            line: line + 1,
            tag: node.tagName.text,
            snippet: node.getText(sourceFile).replace(/\s+/g, ' ').trim(),
          });
        }
      }
    }
    ts.forEachChild(node, visit);
  }

  visit(sourceFile);
  return violations;
}

export function scanProhibitedAriaLabels(baseDir = repoRoot) {
  const tsxFiles = [];
  for (const rootDir of discoverAriaScanRoots(baseDir)) {
    collectTsxFiles(rootDir, tsxFiles);
  }
  tsxFiles.sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));

  const allViolations = [];
  for (const fullPath of tsxFiles) {
    const rel = path.relative(baseDir, fullPath).split(path.sep).join('/');
    const sourceText = fs.readFileSync(fullPath, 'utf8');
    for (const violation of findProhibitedAriaLabelViolations(sourceText, rel)) {
      allViolations.push({ file: rel, ...violation });
    }
  }
  return allViolations;
}

function main() {
  const args = process.argv.slice(2);
  if (args.includes('--stdin')) {
    const sourceText = fs.readFileSync(0, 'utf8');
    const violations = findProhibitedAriaLabelViolations(sourceText, 'stdin.tsx');
    process.stdout.write(JSON.stringify(violations));
    return;
  }

  process.stdout.write(JSON.stringify(scanProhibitedAriaLabels(repoRoot)));
}

if (process.argv[1] && path.resolve(process.argv[1]) === __filename) {
  main();
}
