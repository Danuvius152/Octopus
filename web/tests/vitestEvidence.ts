import { appendFileSync, mkdirSync } from 'node:fs'
import { writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { experimental_getRunnerTask } from 'vitest/node'
import type { Reporter, TestCase, TestModule, TestRunEndReason, TestSpecification, TestSuite, Vitest } from 'vitest/node'

function taskPath(task: TestSuite | TestCase) {
  const path = [task.name]
  for (let parent = task.parent; parent.type !== 'module'; parent = parent.parent) path.unshift(parent.name)
  return path
}

function caseCounts(module: TestModule) {
  const counts: Record<string, number> = {}
  for (const test of module.children.allTests()) {
    // beforeAll failures change even todo tasks to skip in the JSON reporter.
    const status = experimental_getRunnerTask(test).mode === 'todo' ? 'todo' : test.result().state
    counts[status] = (counts[status] ?? 0) + 1
  }
  return counts
}

function affectedCases(scope: TestModule | TestSuite) {
  if (!scope.errors().length) return undefined
  // options retains the original mode when failed hooks skip their children.
  return Array.from(scope.children.allTests())
    .filter(test => test.options.mode !== 'skip' && test.options.mode !== 'todo')
    .map(test => ({ path: taskPath(test), location: test.location }))
}

export class VitestEvidence implements Reporter {
  private selected: { project: string; file: string }[] = []
  private directory: string

  constructor(directory: string) {
    this.directory = directory
  }

  onInit({ logger }: Vitest) {
    mkdirSync(this.directory, { mode: 0o700 })
    const logError = logger.error.bind(logger)
    logger.error = (...args) => {
      // Vitest 4.1 logs these coordinator failures without failing its run.
      // Test console messages and raw subprocess output use the streams.
      const message: unknown = args[0]
      if (typeof message === 'string' && (message === 'error during close'
        || /^\[vitest-pool\]: (Timeout terminating|Failed to terminate) /.test(message))) {
        this.shutdownError(message)
      }
      logError(...args)
    }
  }

  onTestRunStart(specifications: readonly TestSpecification[]) {
    this.selected = specifications.map(spec => ({ project: spec.project.name, file: spec.moduleId }))
  }

  async onTestRunEnd(
    modules: readonly TestModule[],
    unhandledErrors: Parameters<NonNullable<Reporter['onTestRunEnd']>>[1],
    reason: TestRunEndReason,
  ) {
    const errors = (items: typeof unhandledErrors) => items.map(error => ({
      message: error.message ?? String(error), stack: error.stack,
    }))
    const report = {
      reason,
      selected: this.selected,
      modules: modules.map(module => ({
        project: module.project.name,
        file: module.moduleId,
        state: module.state(),
        counts: caseCounts(module),
        errors: errors(module.errors()),
        affected: affectedCases(module),
        suites: Array.from(module.children.allSuites(), suite => ({
          path: taskPath(suite), location: suite.location, state: suite.state(),
          todo: experimental_getRunnerTask(suite).mode === 'todo',
          // Sibling describe blocks can have identical titles.
          children: [...new Set(suite.children.array().map(child =>
            child.type === 'test' ? child.result().state : child.state()))],
          errors: errors(suite.errors()), affected: affectedCases(suite),
        })),
      })),
      unhandled_errors: errors(unhandledErrors),
    }
    await writeFile(join(this.directory, 'run.json'), JSON.stringify(report) + '\n', { flag: 'wx', mode: 0o600 })
  }

  onProcessTimeout() {
    this.shutdownError('Vitest process timeout')
  }

  private shutdownError(message: string) {
    // Vitest can exit immediately after the timeout callback, long after run.json.
    process.exitCode ||= 1
    appendFileSync(join(this.directory, 'shutdown.log'), message + '\n', { mode: 0o600 })
  }
}
