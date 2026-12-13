import path from "node:path";
import ts from "typescript";
import { expect, it } from "vitest";

it("includes the external message sample in the app's incremental build inputs", () => {
  const web = path.resolve(import.meta.dirname, "..");
  const config = ts.getParsedCommandLineOfConfigFile(path.join(web, "tsconfig.app.json"), {}, {
    ...ts.sys,
    onUnRecoverableConfigFileDiagnostic(diagnostic) {
      throw new Error(ts.flattenDiagnosticMessageText(diagnostic.messageText, "\n"));
    },
  });
  expect(config?.fileNames).toContain(path.resolve(web, "../tests/fixtures/legacy-message-extension.json"));
});
