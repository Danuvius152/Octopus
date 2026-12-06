import { realpathSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { defineConfig, normalizePath, searchForWorkspaceRoot, type Plugin } from 'vite'
import { configDefaults } from 'vitest/config'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { VitestEvidence } from './tests/vitestEvidence'
import { OFFLINE_VITE_HMR_PATH } from './e2e/vite-hmr'
import { pdfjsAssets } from './pdfjs-assets'

const apiTarget = `http://localhost:${process.env.OCTOPUS_API_PORT || '8000'}`
const webCache = normalizePath(fileURLToPath(new URL('./.cache/', import.meta.url)))
const webCachePattern = new RegExp('^' + webCache.replace(/[.*+?^$(){}|[\]\\]/g, '\\$&'))
const evidenceDirectory = process.env.OCTOPUS_VITEST_EVIDENCE_DIR
const evidence = evidenceDirectory ? new VitestEvidence(evidenceDirectory) : undefined
const evidencePlugin: Plugin | undefined = evidence && {
  name: 'octopus-vitest-evidence',
  configureVitest({ vitest }) {
    // The inline projects use this root config's instance even when Vite
    // reloads the inherited config for each project.
    if (!vitest.config.reporters.includes(evidence)) vitest.config.reporters.push(evidence)
  },
}

// https://vite.dev/config/
export default defineConfig({
  plugins: [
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
    proxy: {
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
    ...(evidence && { includeTaskLocation: true, onUnhandledError: evidence.onUnhandledError }),
    projects: [
      {
        extends: true,
        plugins: [evidencePlugin],
        test: {
          name: 'frontend',
          exclude: [...configDefaults.exclude, 'e2e/**', 'tests/**'],
          environment: 'jsdom',
          globals: true,
          setupFiles: './src/test-setup.ts',
        },
      },
      {
        extends: true,
        plugins: [evidencePlugin],
        test: {
          name: 'tooling',
          include: configDefaults.include.map(pattern => `tests/${pattern}`),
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
