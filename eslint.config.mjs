import js from '@eslint/js';
import { defineConfig } from 'eslint/config';
import reactHooks from 'eslint-plugin-react-hooks';
import globals from 'globals';
import tseslint from 'typescript-eslint';

const BROWSER_TS_FILES = [
  'frontend/src/**/*.{ts,tsx}',
  'adapters/*/frontend/**/*.{ts,tsx}',
  'demo/src/**/*.{ts,tsx}',
];
const NODE_TS_FILES = ['demo/tests/**/*.ts', 'vite.config.mts'];
const NODE_SCRIPT_FILES = ['frontend/scripts/**/*.mjs', 'demo/scripts/**/*.mjs'];
const ALL_LINT_FILES = [...BROWSER_TS_FILES, ...NODE_TS_FILES, ...NODE_SCRIPT_FILES];

export default defineConfig([
  {
    ignores: [
      'hub/web/**',
      'adapters/*/ui/**',
      'demo/dist/**',
      'node_modules/**',
      'plugin_sdk/**',
      'tests/**',
      'eslint.config.mjs',
    ],
  },
  {
    files: ALL_LINT_FILES,
    extends: [js.configs.recommended],
    linterOptions: {
      reportUnusedDisableDirectives: 'error',
    },
    rules: {
      'no-empty': ['error', { allowEmptyCatch: true }],
    },
  },
  {
    files: [...BROWSER_TS_FILES, ...NODE_TS_FILES],
    extends: [tseslint.configs.recommended],
    rules: {
      '@typescript-eslint/no-unused-vars': [
        'error',
        {
          argsIgnorePattern: '^_',
          varsIgnorePattern: '^_',
          caughtErrorsIgnorePattern: '^_',
          ignoreRestSiblings: true,
        },
      ],
    },
  },
  {
    files: BROWSER_TS_FILES,
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: 'module',
      globals: globals.browser,
    },
    plugins: {
      'react-hooks': reactHooks,
    },
    rules: {
      'react-hooks/rules-of-hooks': 'error',
      'react-hooks/exhaustive-deps': 'error',
    },
  },
  {
    files: ['frontend/src/**/*.test.ts', 'adapters/*/frontend/**/*.test.ts'],
    languageOptions: {
      globals: {
        ...globals.browser,
        ...globals.node,
      },
    },
  },
  {
    files: [...NODE_TS_FILES, ...NODE_SCRIPT_FILES],
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: 'module',
      globals: globals.node,
    },
  },
]);
