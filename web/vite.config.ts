import { realpathSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { defineConfig, normalizePath, searchForWorkspaceRoot, type Plugin } from 'vite'
import { configDefaults } from 'vitest/config'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { VitestEvidence } from './tests/vitestEvidence'
import { VitestSelection } from './tests/vitestSelection'
import { OFFLINE_VITE_HMR_PATH } from './e2e/vite-hmr'
import { pdfjsAssets } from './pdfjs-assets'

const apiTarget = `http://localhost:${process.env.OCTOPUS_API_PORT || '8000'}`
const mockE2E = process.env.OCTOPUS_E2E_SCOPE === 'mock'
const webCache = normalizePath(fileURLToPath(new URL('./.cache/', import.meta.url)))
const webCachePattern = new RegExp('^' + webCache.replace(/[.*+?^$(){}|[\]\\]/g, '\\$&'))
const evidenceDirectory = process.env.OCTOPUS_VITEST_EVIDENCE_DIR
const evidence = evidenceDirectory ? new VitestEvidence(evidenceDirectory) : undefined
const selection = new VitestSelection()
const generatedTestExcludes = [...configDefaults.exclude, '**/.cache/**',
  'dist/**', 'coverage/**', 'test-results/**', 'playwright-report/**']
const verificationPlugin: Plugin = {
  name: 'octopus-vitest-verification',
  configureVitest({ vitest }) {
    // The inline projects use this root config's instance even when Vite
    // reloads the inherited config for each project.
    selection.register(vitest)
    if (evidence && !vitest.config.reporters.includes(evidence)) vitest.config.reporters.push(evidence)
  },
}

// https://vite.dev/config/
export default defineConfig({
  // Existing HTML entry points still resolve. Missing routes must return an
  // error so a mock browser test cannot mistake the SPA shell for an asset.
  ...(mockE2E && { appType: 'mpa' }),
  plugins: [
    {
      name: 'preload-startup',
      apply: 'build',
      // main imports both modules immediately but must catch import errors
      // before rendering.
      transformIndexHtml(_html, { chunk }) {
        return chunk?.dynamicImports.map(file => ({
          tag: 'link',
          attrs: { rel: 'modulepreload', crossorigin: true, href: '/' + file },
          injectTo: 'head' as const,
        }))
      },
    },
    // The checkout cache also serves already optimized dependencies.
    react({ exclude: [/\/node_modules\//, webCachePattern] }),
    tailwindcss(),
    pdfjsAssets(),
  ],
  // Dependency optimization writes to the checkout's cache. Each E2E dev
  // server can choose a directory so its optimization keeps the other stable.
  cacheDir: process.env.VITE_CACHE_DIR || '.cache/vite',
  // Prepare dependencies for the lazy source and PDF readers so first use
  // doesn't reload open tabs during development.
  optimizeDeps: { include: ['highlight.js', 'pdfjs-dist/legacy/build/pdf.mjs'] },
  server: {
    ...(process.env.OCTOPUS_E2E_MODE === 'offline' && { hmr: { path: OFFLINE_VITE_HMR_PATH } }),
    // Worktrees reuse installed dependencies; font URLs resolve to that
    // directory's real path, which can be outside this checkout.
    fs: { allow: [searchForWorkspaceRoot(fileURLToPath(new URL('.', import.meta.url))),
      realpathSync(new URL('./node_modules', import.meta.url))] },
    proxy: mockE2E ? undefined : {
      '/api': apiTarget,
      // Applications are served by the backend out of their own directories
      // (applications.md §3); the dev server has to forward them or the
      // in-app iframe 404s on :5173/:5174.
      '/apps': apiTarget,
      '/ws': { target: apiTarget, ws: true },
      '/health': apiTarget,
    },
  },
  test: {
    allowOnly: false,
    passWithNoTests: false,
    ...(evidence && { includeTaskLocation: true }),
    projects: [
      {
        extends: true,
        plugins: [verificationPlugin],
        test: {
          name: 'frontend',
          exclude: [...generatedTestExcludes, 'e2e/**', 'tests/**'],
          environment: 'jsdom',
          globals: true,
          setupFiles: './src/test-setup.ts',
        },
      },
      {
        extends: true,
        plugins: [verificationPlugin],
        test: {
          name: 'tooling',
          include: configDefaults.include.map(pattern => `tests/${pattern}`),
          exclude: generatedTestExcludes,
          environment: 'node',
        },
      },
    ],
    coverage: {
      provider: 'v8',
      include: ['src/**/*.{ts,tsx}'],
      exclude: ['src/**/*.test.{ts,tsx}', 'src/**/*.fixture.ts', 'src/test-setup.ts', 'src/test-support/**',
        'src/components/chatViewport.test-support.ts', 'src/api/contracts.ts'],
      reporter: ['text', 'json', 'json-summary', 'html'],
    },
  },
})
