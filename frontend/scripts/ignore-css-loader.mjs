import * as nodeModule from 'node:module';

const CSS_STUB_SOURCE = 'export default {};\n';
const ASYNC_CSS_HOOK_URL = `data:text/javascript;base64,${Buffer.from(
  `export async function load(url, context, nextLoad) {
  if (typeof url === 'string' && url.split('?', 1)[0].endsWith('.css')) {
    return { format: 'module', shortCircuit: true, source: ${JSON.stringify(CSS_STUB_SOURCE)} };
  }
  return nextLoad(url, context);
}
`,
  'utf8',
).toString('base64')}`;

export function isCssModuleUrl(url) {
  return typeof url === 'string' && url.split('?', 1)[0].endsWith('.css');
}

export function installIgnoreCssLoader(mod = nodeModule, selfUrl = import.meta.url) {
  const require = mod.createRequire(selfUrl);
  require.extensions['.css'] = () => {};

  if (typeof mod.registerHooks === 'function') {
    mod.registerHooks({
      load(url, context, nextLoad) {
        if (isCssModuleUrl(url)) {
          return {
            format: 'module',
            shortCircuit: true,
            source: CSS_STUB_SOURCE,
          };
        }
        return nextLoad(url, context);
      },
    });
    return 'registerHooks';
  }

  if (typeof mod.register === 'function') {
    mod.register(ASYNC_CSS_HOOK_URL);
    return 'register';
  }

  return 'requireExtensions';
}

installIgnoreCssLoader();
