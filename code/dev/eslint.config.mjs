import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import { defineConfig, globalIgnores } from 'eslint/config'

export default defineConfig([
  // .eslintrc.js is the pre-flat-config leftover from create-react-app; ESLint 9
  // never reads it, so linting it as source only reports its own module.exports.
  globalIgnores(['dist', '.eslintrc.js']),
  {
    files: ['**/*.{js,jsx}'],
    extends: [
      js.configs.recommended,
      reactHooks.configs['recommended-latest'],
      reactRefresh.configs.vite,
    ],
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
      parserOptions: {
        ecmaVersion: 'latest',
        ecmaFeatures: { jsx: true },
        sourceType: 'module',
      },
    },
    rules: {
      'no-unused-vars': ['error', { varsIgnorePattern: '^[A-Z_]' }],
      // react-refresh/only-export-components flags the standard pattern of
      // colocating a React context and its hook in one file; that is a
      // Fast Refresh concern only and does not affect correctness.
      'react-refresh/only-export-components': 'off',
    },
  },
  {
    // The CommonJS build-tool configs run under Node, not in the browser.
    // (vite.config.js is ESM that Vite bundles itself, so it is not listed.)
    files: ['tailwind.config.js', '**/*.cjs'],
    languageOptions: {
      globals: globals.node,
      sourceType: 'commonjs',
    },
  },
])
