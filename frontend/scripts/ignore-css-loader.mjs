import { createRequire, registerHooks } from 'node:module';

const require = createRequire(import.meta.url);
require.extensions['.css'] = () => {};

if (typeof registerHooks === 'function') {
  registerHooks({
    load(url, context, nextLoad) {
      if (url.endsWith('.css')) {
        return {
          format: 'module',
          shortCircuit: true,
          source: 'export default {};\n',
        };
      }
      return nextLoad(url, context);
    },
  });
}
