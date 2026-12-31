import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const indexCssPath = path.resolve(__dirname, '..', 'index.css');
const indexCss = fs.readFileSync(indexCssPath, 'utf8');

function extractThemeBlock(css: string, headerPattern: RegExp): Record<string, string> {
  const match = headerPattern.exec(css);
  assert.ok(match, `Expected CSS theme block matching ${headerPattern}`);
  const body = match[1];
  const tokens: Record<string, string> = {};
  const declRe = /(--[a-z0-9-]+)\s*:\s*([^;]+);/gi;
  for (const decl of body.matchAll(declRe)) {
    tokens[decl[1]] = decl[2].trim();
  }
  return tokens;
}

function resolveCssToken(tokens: Record<string, string>, name: string, depth = 0): string {
  assert.ok(depth < 8, `Circular CSS custom property reference for ${name}`);
  const raw = tokens[name];
  assert.ok(raw, `Missing CSS custom property ${name}`);
  const varMatch = /^var\(\s*(--[a-z0-9-]+)\s*\)$/i.exec(raw);
  if (varMatch) {
    return resolveCssToken(tokens, varMatch[1], depth + 1);
  }
  return raw;
}

function parseHexColor(hex: string): [number, number, number] {
  const m = /^#([0-9a-f]{6})$/i.exec(hex.trim());
  assert.ok(m, `Expected 6-digit hex color, got ${hex}`);
  const intVal = Number.parseInt(m[1], 16);
  return [(intVal >> 16) & 0xff, (intVal >> 8) & 0xff, intVal & 0xff];
}

function blendOver(
  fg: [number, number, number],
  alpha: number,
  bg: [number, number, number],
): [number, number, number] {
  return [
    Math.round(fg[0] * alpha + bg[0] * (1 - alpha)),
    Math.round(fg[1] * alpha + bg[1] * (1 - alpha)),
    Math.round(fg[2] * alpha + bg[2] * (1 - alpha)),
  ];
}

function relativeLuminance([r, g, b]: [number, number, number]): number {
  const channel = (v: number): number => {
    const s = v / 255;
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
}

function contrastRatio(fg: [number, number, number], bg: [number, number, number]): number {
  const l1 = relativeLuminance(fg);
  const l2 = relativeLuminance(bg);
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}

test('segmented control selected count uses --accent-primary-text with WCAG AA contrast in light and dark themes', () => {
  const lightTokens = extractThemeBlock(
    indexCss,
    /:root,\s*:root\[data-theme="light"\],\s*:host,\s*:host\(\[data-theme="light"\]\),\s*\.dm-shell\[data-theme="light"\]\s*\{([\s\S]*?)\n\}/,
  );
  const darkTokens = extractThemeBlock(
    indexCss,
    /:root\[data-theme="dark"\],\s*:host\(\[data-theme="dark"\]\),\s*\.dm-shell\[data-theme="dark"\]\s*\{([\s\S]*?)\n\}/,
  );

  const lightAccentText = resolveCssToken(lightTokens, '--accent-primary-text');
  const lightThumbBg = resolveCssToken(lightTokens, '--thumb-glass-bg-color');
  assert.equal(lightAccentText.toUpperCase(), '#1664FF');
  assert.equal(lightThumbBg.toUpperCase(), '#FFFFFF');

  const darkAccentText = resolveCssToken(darkTokens, '--accent-primary-text');
  const darkThumbBg = resolveCssToken(darkTokens, '--thumb-glass-bg-color');
  assert.equal(darkAccentText.toUpperCase(), '#93C5FD');
  assert.equal(darkThumbBg.toUpperCase(), '#2A3852');

  const lightRatio = contrastRatio(parseHexColor(lightAccentText), parseHexColor(lightThumbBg));
  assert.ok(
    lightRatio >= 4.5,
    `Expected light mode segmented count contrast >= 4.5:1, got ${lightRatio.toFixed(2)}:1`,
  );

  const darkRatio = contrastRatio(parseHexColor(darkAccentText), parseHexColor(darkThumbBg));
  assert.ok(
    darkRatio >= 4.5,
    `Expected dark mode segmented count contrast >= 4.5:1, got ${darkRatio.toFixed(2)}:1`,
  );

  // Also verify worst-case contrast at the 6% white top sheen edge of --thumb-glass-sheen.
  const darkThumbSheenTop = blendOver([255, 255, 255], 0.06, parseHexColor(darkThumbBg));
  const darkSheenRatio = contrastRatio(parseHexColor(darkAccentText), darkThumbSheenTop);
  assert.ok(
    darkSheenRatio >= 4.5,
    `Expected dark mode segmented count contrast on top sheen >= 4.5:1, got ${darkSheenRatio.toFixed(2)}:1`,
  );

  assert.match(
    indexCss,
    /\.hg-segmented-item\.is-selected\s+\.hg-segmented-count,\s*\.hg-segmented-item\.is-active\s+\.hg-segmented-count\s*\{[^}]*color:\s*var\(--accent-primary-text\);/,
  );
});
