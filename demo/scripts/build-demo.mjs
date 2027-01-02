import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import zlib from 'node:zlib';
import * as esbuild from 'esbuild';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
export const demoDir = path.resolve(__dirname, '..');
export const repoRoot = path.resolve(demoDir, '..');

const CRC32_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let i = 0; i < 256; i += 1) {
    let c = i;
    for (let k = 0; k < 8; k += 1) {
      c = (c & 1) !== 0 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    }
    table[i] = c >>> 0;
  }
  return table;
})();

function crc32(buf) {
  let crc = 0xffffffff;
  for (let i = 0; i < buf.length; i += 1) {
    crc = CRC32_TABLE[(crc ^ buf[i]) & 0xff] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function createZipBuffer(entries) {
  const localParts = [];
  const centralParts = [];
  let offset = 0;

  for (const entry of entries) {
    const nameBuf = Buffer.from(entry.name, 'utf8');
    const rawBuf = Buffer.isBuffer(entry.data) ? entry.data : Buffer.from(entry.data, 'utf8');
    const compressedBuf = zlib.deflateRawSync(rawBuf, { level: 9 });
    const checksum = crc32(rawBuf);

    const localHeader = Buffer.alloc(30);
    localHeader.writeUInt32LE(0x04034b50, 0); // local file header signature
    localHeader.writeUInt16LE(20, 4); // version needed to extract
    localHeader.writeUInt16LE(0x0800, 6); // UTF-8 filename encoding
    localHeader.writeUInt16LE(8, 8); // DEFLATE
    localHeader.writeUInt16LE(0, 10); // mod time
    localHeader.writeUInt16LE(0x5421, 12); // mod date
    localHeader.writeUInt32LE(checksum, 14);
    localHeader.writeUInt32LE(compressedBuf.length, 18);
    localHeader.writeUInt32LE(rawBuf.length, 22);
    localHeader.writeUInt16LE(nameBuf.length, 26);
    localHeader.writeUInt16LE(0, 28); // extra len

    localParts.push(localHeader, nameBuf, compressedBuf);

    const centralHeader = Buffer.alloc(46);
    centralHeader.writeUInt32LE(0x02014b50, 0); // central dir signature
    centralHeader.writeUInt16LE(20, 4); // version made by
    centralHeader.writeUInt16LE(20, 6); // version needed
    centralHeader.writeUInt16LE(0x0800, 8); // UTF-8 flag
    centralHeader.writeUInt16LE(8, 10); // DEFLATE
    centralHeader.writeUInt16LE(0, 12);
    centralHeader.writeUInt16LE(0x5421, 14);
    centralHeader.writeUInt32LE(checksum, 16);
    centralHeader.writeUInt32LE(compressedBuf.length, 20);
    centralHeader.writeUInt32LE(rawBuf.length, 24);
    centralHeader.writeUInt16LE(nameBuf.length, 28);
    centralHeader.writeUInt16LE(0, 30);
    centralHeader.writeUInt16LE(0, 32);
    centralHeader.writeUInt16LE(0, 34);
    centralHeader.writeUInt16LE(0, 36);
    centralHeader.writeUInt32LE(0, 38);
    centralHeader.writeUInt32LE(offset, 42);

    centralParts.push(centralHeader, nameBuf);
    offset += localHeader.length + nameBuf.length + compressedBuf.length;
  }

  const centralSize = centralParts.reduce((sum, b) => sum + b.length, 0);
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0);
  eocd.writeUInt16LE(0, 4);
  eocd.writeUInt16LE(0, 6);
  eocd.writeUInt16LE(entries.length, 8);
  eocd.writeUInt16LE(entries.length, 10);
  eocd.writeUInt32LE(centralSize, 12);
  eocd.writeUInt32LE(offset, 16);
  eocd.writeUInt16LE(0, 20);

  return Buffer.concat([...localParts, ...centralParts, eocd]);
}

function escapeInlineTagContent(text, tagName) {
  const re = new RegExp(`</${tagName}`, 'gi');
  return text.replace(re, `<\\/${tagName}`);
}

function isSubpath(candidate, parentDir) {
  const rel = path.relative(parentDir, candidate);
  return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel));
}

export function isDemoShimSourceDir(resolveDir, targetRepoRoot = repoRoot, targetDemoDir = demoDir) {
  if (!resolveDir) {
    return false;
  }
  const resolved = path.resolve(resolveDir);
  if (
    isSubpath(resolved, path.resolve(targetRepoRoot, 'frontend', 'src')) ||
    isSubpath(resolved, path.resolve(targetDemoDir))
  ) {
    return true;
  }
  const adaptersDir = path.resolve(targetRepoRoot, 'adapters');
  const relToAdapters = path.relative(adaptersDir, resolved);
  if (!relToAdapters || relToAdapters.startsWith('..') || path.isAbsolute(relToAdapters)) {
    return false;
  }
  const parts = relToAdapters.split(path.sep);
  return parts.length >= 2 && Boolean(parts[0]) && parts[1] === 'frontend';
}

export function createDemoShimPlugin({
  repoRoot: targetRepoRoot = repoRoot,
  demoDir: targetDemoDir = demoDir,
} = {}) {
  return {
    name: 'xmhub-demo-shims',
    setup(build) {
      const shimsDir = path.join(targetDemoDir, 'src', 'shims');

      const mapShim = (pattern, targetFile) => {
        const targetPath = path.join(shimsDir, targetFile);
        build.onResolve({ filter: pattern }, (args) => {
          const importer = path.resolve(args.importer || '');
          if (importer === targetPath) {
            return undefined;
          }
          if (
            isDemoShimSourceDir(args.resolveDir, targetRepoRoot, targetDemoDir) ||
            isSubpath(importer, path.resolve(targetDemoDir))
          ) {
            return { path: targetPath };
          }
          return undefined;
        });
      };

      mapShim(/(?:^\.\/|(?:^|\/)lib\/)navigation(?:\.ts)?$/, 'demoNavigation.ts');
      mapShim(/(?:^|\/)lib\/webApps(?:\.ts)?$/, 'demoWebApps.ts');
      mapShim(/(?:^|\/)lib\/nvrPlayer(?:\.ts)?$/, 'demoNvrPlayer.ts');
      mapShim(/(?:^|\/)lib\/nvrAudioDecoder(?:\.ts)?$/, 'demoNvrAudioDecoder.ts');

      build.onResolve({ filter: /\.svg\?inline$/ }, (args) => {
        const cleanRel = args.path.replace(/\?inline$/, '');
        const resolved = path.resolve(args.resolveDir, cleanRel);
        return { path: resolved, namespace: 'demo-inline-svg' };
      });

      build.onLoad({ filter: /.*/, namespace: 'demo-inline-svg' }, (args) => ({
        contents: fs.readFileSync(args.path),
        loader: 'dataurl',
      }));
    },
  };
}

export async function buildDemo({
  repoRoot: targetRepoRoot = repoRoot,
  demoDir: targetDemoDir = demoDir,
  distDir: targetDistDir = path.join(targetDemoDir, 'dist'),
  quiet = false,
} = {}) {
  const siteDir = path.join(targetDistDir, 'site');
  const siteAssetsDir = path.join(siteDir, 'assets');
  const offlineDir = path.join(targetDistDir, 'offline');

  fs.rmSync(targetDistDir, { recursive: true, force: true });
  fs.mkdirSync(siteAssetsDir, { recursive: true });
  fs.mkdirSync(offlineDir, { recursive: true });

  await esbuild.build({
    entryPoints: [path.join(targetDemoDir, 'src', 'main.tsx')],
    bundle: true,
    format: 'iife',
    platform: 'browser',
    target: ['es2020', 'chrome96', 'safari15'],
    minify: true,
    jsx: 'automatic',
    outfile: path.join(siteAssetsDir, 'demo.js'),
    plugins: [createDemoShimPlugin({ repoRoot: targetRepoRoot, demoDir: targetDemoDir })],
    loader: {
      '.png': 'dataurl',
      '.svg': 'dataurl',
      '.woff2': 'dataurl',
    },
    define: {
      'process.env.NODE_ENV': '"production"',
    },
  });

  const bundledJs = fs.readFileSync(path.join(siteAssetsDir, 'demo.js'), 'utf8');
  const bundledCssPath = path.join(siteAssetsDir, 'demo.css');
  const bundledCss = fs.existsSync(bundledCssPath) ? fs.readFileSync(bundledCssPath, 'utf8') : '';
  const themeInitJs = fs.readFileSync(path.join(targetRepoRoot, 'hub', 'web', 'theme-init.js'), 'utf8');
  const hubIconDataUrl = `data:image/png;base64,${fs.readFileSync(path.join(targetRepoRoot, 'hub', 'web', 'icon.png')).toString('base64')}`;

  const commonHeadMeta = `  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="hub-ui-engine" content="react-hyperglass" />
  <meta name="session-token" content="demo-hub-session" />
  <meta name="csrf-token" content="demo-hub-csrf" />
  <title>Xiaomi NAS Plugin Hub · 交互演示</title>
  <link rel="icon" type="image/png" href="${hubIconDataUrl}" />
  <script>${escapeInlineTagContent(themeInitJs, 'script')}</script>`;

  const siteHtml = `<!DOCTYPE html>
<html lang="zh-CN" data-demo-mode="online">
<head>
${commonHeadMeta}
  <link rel="stylesheet" href="./assets/demo.css" />
  <script defer src="./assets/demo.js"></script>
</head>
<body>
  <div id="demoRoot"></div>
</body>
</html>
`;

  const offlineHtml = `<!DOCTYPE html>
<html lang="zh-CN" data-demo-mode="offline">
<head>
${commonHeadMeta}
  <style>${escapeInlineTagContent(bundledCss, 'style')}</style>
</head>
<body>
  <div id="demoRoot"></div>
  <script>${escapeInlineTagContent(bundledJs, 'script')}</script>
</body>
</html>
`;

  fs.writeFileSync(path.join(siteDir, 'index.html'), siteHtml, 'utf8');
  fs.writeFileSync(path.join(siteDir, '.nojekyll'), '', 'utf8');
  fs.writeFileSync(path.join(offlineDir, 'index.html'), offlineHtml, 'utf8');

  const readmeTxt = [
    'Xiaomi NAS Plugin Hub 离线交互体验包',
    '',
    '使用方法：请先将压缩包完整解压到任意目录，再双击打开「index.html」，或将其拖入 Chrome、Edge、Safari 等现代浏览器即可直接体验。',
    '',
    '注意事项：',
    '- 本体验包完全在浏览器本地运行，无需连接真实小米 NAS，也不会修改任何设备或本地磁盘数据。',
    '- 请避免直接在系统自带的压缩包预览窗口中双击打开网页，部分系统会限制临时解压路径导致页面加载不完整。',
    '- 界面中的所有状态变更（安装、卸载、启停容器、调整策略等）均保存在当前页面的内存中，点击顶部「重置数据」或刷新页面即可恢复初始状态。',
    '',
  ].join('\r\n');

  const zipBuffer = createZipBuffer([
    { name: 'xiaomi-nas-plugin-hub-demo/index.html', data: Buffer.from(offlineHtml, 'utf8') },
    { name: 'xiaomi-nas-plugin-hub-demo/使用说明.txt', data: Buffer.from(readmeTxt, 'utf8') },
  ]);
  const zipPath = path.join(siteDir, 'xiaomi-nas-plugin-hub-demo-offline.zip');
  fs.writeFileSync(zipPath, zipBuffer);

  const summary = {
    siteJsBytes: Buffer.byteLength(bundledJs),
    siteCssBytes: Buffer.byteLength(bundledCss),
    offlineHtmlBytes: Buffer.byteLength(offlineHtml),
    offlineZipBytes: zipBuffer.length,
    zipPath: path.relative(targetRepoRoot, zipPath).split(path.sep).join('/'),
  };
  if (!quiet) {
    console.log(JSON.stringify(summary, null, 2));
  }
  return summary;
}

if (process.argv[1] && path.resolve(process.argv[1]) === __filename) {
  buildDemo().catch((err) => {
    console.error(err);
    process.exitCode = 1;
  });
}
