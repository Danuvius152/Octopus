import { createTagsFilter } from '@vitest/runner/utils'
import { TestsNotFoundError } from 'vitest/node'
import type { Reporter, TestCase, TestModule, TestRunEndReason, TestSpecification, TestSuite, Vitest } from 'vitest/node'

function matchesNameAndLine(test: TestCase, pattern: RegExp | undefined, lines: readonly number[] | undefined) {
  // The native name filter joins the suite and case names with spaces.
  // A line filter can select the case itself or an enclosing suite.
  const names = []
  let matchesLine = !lines?.length
  for (let item: TestCase | TestSuite | TestModule = test; item.type !== 'module'; item = item.parent) {
    names.unshift(item.name)
    if (item.location && lines?.includes(item.location.line)) matchesLine = true
  }
  return matchesLine && (!pattern || names.join(' ').match(pattern) !== null)
}

function hasSelectedTest(specification: TestSpecification) {
  const module = specification.testModule
  if (!module) return false
  const config = specification.project.serializedConfig
  const name = specification.testNamePattern ?? config.testNamePattern
  const tags = specification.testTagsFilter ?? config.tagsFilter
  const matchesTags = tags && createTagsFilter(tags, config.tags)
  for (const test of module.children.allTests()) {
    if (specification.testIds && !specification.testIds.includes(test.id)) continue
    if (matchesTags && !matchesTags(test.tags)) continue
    if (matchesNameAndLine(test, name, specification.testLines)) return true
  }
  return false
}

export class VitestSelection implements Reporter {
  private specifications: readonly TestSpecification[] = []

  register(vitest: Vitest) {
    if (vitest.config.watch || vitest.config.reporters.includes(this)) return
    vitest.config.reporters.push(this)

    // The CLI logs some start errors before collection without setting an exit status.
    // Vitest already owns the result of an ordinary empty file selection.
    const start = vitest.start.bind(vitest)
    vitest.start = async filters => {
      try {
        return await start(filters)
      } catch (error) {
        if (!(error instanceof TestsNotFoundError)) process.exitCode ||= 1
        throw error
      }
    }
  }

  onTestRunStart(specifications: readonly TestSpecification[]) {
    this.specifications = specifications
  }

  onTestRunEnd(modules: readonly TestModule[], _errors: unknown, reason: TestRunEndReason) {
    if (reason !== 'passed' || !this.specifications.length) return
    for (const module of modules) {
      for (const test of module.children.allTests()) {
        if (test.result().state === 'passed') return
      }
    }
    // The native report marks both filtered and explicitly skipped cases as skipped.
    if (this.specifications.some(hasSelectedTest)) return
    console.error('No tests match the selected filters')
    process.exitCode = 1
  }
}
