import { createStore } from "zustand/vanilla";
import { ApplicationHttpError, InvalidBuildReceipt } from "../api/applications";
import { applications } from "./applicationList";
import { ListWriteError } from "./listState";
import { textDrafts, type TextDraft } from "./textDrafts";
import { errorMessage } from "./utils";

const records = new WeakMap<TextDraft, ApplicationDraft>();

/** App actions retain their own busy/error state after the pane leaves. */
class ApplicationDraft {
  readonly store = createStore(() => ({ busy: false, error: null as string | null }));
  readonly text: TextDraft;
  private readonly id: string;
  constructor(id: string, text: TextDraft) { this.id = id; this.text = text; }

  private async perform(call: () => Promise<unknown>, fallback: string): Promise<boolean> {
    if (!this.text.current() || this.store.getState().busy) return false;
    this.store.setState({ busy: true, error: null });
    try {
      await call();
      return this.text.current();
    } catch (error) {
      if (this.text.current()) this.store.setState({ error: errorMessage(error, fallback) });
      return false;
    } finally {
      if (this.text.current()) this.store.setState({ busy: false });
    }
  }

  async build(): Promise<boolean> {
    const { text, version } = this.text.store.getState();
    if (!text.trim()) return false;
    // Restoring tab text can replace the initial draft without a user edit.
    const sameText = () => this.text.store.getState().text === text;
    const accepted = await this.perform(async () => {
      this.text.consume(version);
      try {
        await applications.build(this.id, text.trim());
      } catch (error) {
        // A build 404 can precede the deletion event for this App.
        if (error instanceof ApplicationHttpError && error.status === 404) throw error;
        if (!(error instanceof ListWriteError)) throw error;
        if ((error.outcome === "refused" || error instanceof InvalidBuildReceipt) && sameText()) {
          this.text.restoreConsumed(version);
        }
        if (error.outcome !== "refused") {
          throw new Error("Outcome unknown. Refresh applications and check the original build session before sending again.");
        }
        throw error;
      }
    }, "Failed to start the build");
    return accepted && sameText() && this.text.clear(version);
  }
  archive() { return this.perform(() => applications.archive(this.id), "Failed to archive"); }
  remove(keepFiles: boolean) { return this.perform(() => applications.remove(this.id, keepFiles), "Deletion is unfinished"); }
}

export function applicationDraft(id: string) {
  const text = textDrafts.get("application", id);
  let record = records.get(text);
  if (!record) { record = new ApplicationDraft(id, text); records.set(text, record); }
  return record;
}

applications.onDeleted(id => textDrafts.remove("application", id));
