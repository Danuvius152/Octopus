import { mkdir, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import type { Reporter, TestModule, TestRunEndReason, TestSpecification, Vitest } from 'vitest/node'

export class VitestEvidence implements Reporter {
  private selected: { project: string; file: string }[] = []
  private directory: string

  constructor(directory: string) {
    this.directory = directory
  }

  onInit({ logger }: Vitest) {
    const logError = logger.error.bind(logger)
    logger.error = (...args) => {
      // Vitest 4.1 logs these coordinator failures without failing its run.
      // Test console messages and raw subprocess output use the streams.
      const message: unknown = args[0]
      if (typeof message === 'string' && (message === 'error during close'
        || /^\[vitest-pool\]: (Timeout terminating|Failed to terminate) /.test(message))) {
        process.exitCode ||= 1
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
        errors: errors(module.errors()),
        suites: Array.from(module.children.allSuites(), suite => ({
          name: suite.fullName, errors: errors(suite.errors()),
        })).filter(suite => suite.errors.length),
      })),
      unhandled_errors: errors(unhandledErrors),
    }
    await mkdir(this.directory, { mode: 0o700 })
    await writeFile(join(this.directory, 'run.json'), JSON.stringify(report) + '\n', { flag: 'wx', mode: 0o600 })
  }

  onProcessTimeout() {
    process.exitCode = 1
  }
}
