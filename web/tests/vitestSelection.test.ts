import { spawnSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { expect, it } from 'vitest'

it('rejects focused tests and an empty selection in the local test command', () => {
  const cache = resolve('.cache')
  mkdirSync(cache, { recursive: true })
  const root = mkdtempSync(join(cache, 'vitest-selection-'))
  try {
    const tests = join(root, 'tests')
    mkdirSync(tests)
    const spec = join(tests, 'selection.test.ts')
    writeFileSync(spec, `
import { it } from 'vitest';
it.only('focused case', () => {});
`)
    const env: NodeJS.ProcessEnv = { ...process.env, CI: '' }
    delete env.OCTOPUS_VITEST_EVIDENCE_DIR
    const run = (args: string[], evidence?: string, config = resolve('vite.config.ts')) => spawnSync('bun', [
      'run', 'test', '--root', root, '--config', config, '--project', 'tooling', ...args,
    ], { encoding: 'utf8', env: { ...env, OCTOPUS_VITEST_EVIDENCE_DIR: evidence } })

    const evidence = join(root, 'evidence')
    const focusedReport = join(root, 'focused.json')
    const focused = run(['selection.test.ts', '--reporter=default', '--reporter=json', `--outputFile=${focusedReport}`], evidence)
    expect(focused.error).toBeUndefined()
    expect(focused.status, focused.stdout + focused.stderr).toBe(1)
    expect(focused.stderr).toContain('Unexpected .only modifier')
    const outcome = JSON.parse(readFileSync(join(evidence, 'run.json'), 'utf8'))
    expect(outcome.reason).toBe('failed')
    expect(outcome.modules[0]).toMatchObject({ project: 'tooling', file: spec, state: 'failed' })
    expect(readFileSync(focusedReport, 'utf8')).toContain('Unexpected .only modifier')

    const empty = run(['absent.test.ts'])
    expect(empty.error).toBeUndefined()
    expect(empty.status, empty.stdout + empty.stderr).toBe(1)
    expect(empty.stderr).toContain('No test files found')

    const absentLine = run([`${join(tests, 'absent.test.ts')}:2`])
    expect(absentLine.status, absentLine.stdout + absentLine.stderr).toBe(1)
    expect(absentLine.stderr).toContain("Couldn't find file")

    const range = run([`${spec}:2-3`])
    expect(range.status, range.stdout + range.stderr).toBe(1)
    expect(range.stderr).toContain('range location filters are not supported')

    const disabledLocations = run([`${spec}:2`, '--includeTaskLocation=false'])
    expect(disabledLocations.status, disabledLocations.stdout + disabledLocations.stderr).toBe(1)
    expect(disabledLocations.stderr).toContain('line number filters while `includeTaskLocation` option is disabled')

    writeFileSync(spec, `
import { describe, it } from 'vitest';
describe('outer suite', () => {
  it('ordinary case', () => {});
  it.skip('skipped case', () => { throw new Error('Skipped cases must stay skipped'); });
});
`)
    const unmatched = run(['-t', 'absent case'])
    expect(unmatched.status, unmatched.stdout + unmatched.stderr).toBe(1)
    expect(unmatched.stderr).toContain('No tests match the selected filters')
    for (const name of ['^outer suite ordinary case$', '^outer suite skipped case$']) {
      const matched = run(['-t', name])
      expect(matched.status, matched.stdout + matched.stderr).toBe(0)
      expect(matched.stdout).toContain(name.includes('ordinary') ? '1 passed' : '2 skipped')
    }

    writeFileSync(spec, [
      "import { describe, it } from 'vitest';",
      "it('first case', () => {});",
      "describe('nested', () => {",
      "  it('second case', () => {});",
      "  it('skips at runtime', ({ skip }) => skip());",
      "});",
    ].join('\n'))
    const report = join(root, 'selection.json')
    const disjoint = run([
      `${spec}:2`, '-t', '^nested second case$', '--reporter=default', '--reporter=json', `--outputFile=${report}`,
    ])
    expect(disjoint.status, disjoint.stdout + disjoint.stderr).toBe(1)
    expect(disjoint.stderr).toContain('No tests match')
    expect(JSON.parse(readFileSync(report, 'utf8')).numPassedTests).toBe(0)

    const selectedSuite = run([`${spec}:3`, '-t', '^nested second case$'])
    expect(selectedSuite.status, selectedSuite.stdout + selectedSuite.stderr).toBe(0)
    expect(selectedSuite.stdout).toContain('1 passed')

    const selectedSkip = run([`${spec}:5`, '-t', '^nested skips at runtime$'])
    expect(selectedSkip.status, selectedSkip.stdout + selectedSkip.stderr).toBe(0)
    expect(selectedSkip.stdout).toContain('3 skipped')

    const taggedConfig = join(root, 'tagged.config.ts')
    writeFileSync(taggedConfig, `
import base from ${JSON.stringify(resolve('vite.config.ts'))};
export default { ...base, test: { ...base.test, tags: [{ name: 'local' }, { name: 'remote' }] } };
`)
    writeFileSync(spec, `
import { it } from 'vitest';
it('first case', { tags: ['local'] }, () => {});
it.skip('second case', { tags: ['remote'] }, () => { throw new Error('Skipped cases must stay skipped'); });
`)
    const disjointTags = run(['--tagsFilter', 'local', '-t', '^second case$'], undefined, taggedConfig)
    expect(disjointTags.status, disjointTags.stdout + disjointTags.stderr).toBe(1)
    expect(disjointTags.stderr).toContain('No tests match the selected filters')

    const matchingSkip = run(['--tagsFilter', 'remote && !local', '-t', '^second case$'], undefined, taggedConfig)
    expect(matchingSkip.status, matchingSkip.stdout + matchingSkip.stderr).toBe(0)
    expect(matchingSkip.stdout).toContain('2 skipped')
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
}, 15_000)
