import { accountFetch as fetch } from "../lib/accountFetch";
/** Typed fetch wrappers for the /api/applications routes (applications.md §5).
 *
 * Applications are agent-built static web apps: the row lives here, the files
 * are served under `/apps/{id}/` and rendered in an iframe. */

import type { ApplicationCreate, ApplicationRead, ApplicationUpdate } from ".";
import { ListWriteError } from "../lib/listState";
import { RequestDeadline } from "../lib/requestDeadline";

const API = window.location.origin;

function authHeaders(token: string): HeadersInit {
  return { "Content-Type": "application/json", Authorization: `Bearer ${token}` };
}

export class ApplicationHttpError extends ListWriteError {
  readonly status: number;
  readonly detail: unknown;

  constructor(status: number, detail: unknown) {
    const message = typeof detail === "string" ? detail
      : detail && typeof detail === "object" && "message" in detail && typeof detail.message === "string"
        ? detail.message : `HTTP ${status}`;
    super(message, status < 500 && status !== 408 ? "refused" : "unknown");
    this.status = status;
    this.detail = detail;
  }
}

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new ApplicationHttpError(res.status, body?.detail);
  }
  return res.json() as Promise<T>;
}

export async function fetchApplications(
  token: string,
  opts: { archived?: boolean; signal?: AbortSignal } = {}
): Promise<ApplicationRead[]> {
  const query = opts.archived ? "?archived=true" : "";
  return json(
    await fetch(`${API}/api/applications${query}`, { headers: authHeaders(token), signal: opts.signal })
  );
}

/** Archive an application: it leaves every list but the Applications page's
 * Archived section, keeping its row and its files, so restoring it puts it
 * back exactly as it was. */
export async function archiveApplication(
  token: string,
  id: string
): Promise<ApplicationRead> {
  return json(
    await fetch(`${API}/api/applications/${encodeURIComponent(id)}/archive`, {
      method: "POST",
      headers: authHeaders(token),
    })
  );
}

export async function deleteApplication(token: string, id: string, keepFiles: boolean): Promise<void> {
  const response = await fetch(`${API}/api/applications/${encodeURIComponent(id)}?keep_files=${keepFiles}`, {
    method: "DELETE", headers: authHeaders(token),
  });
  if (!response.ok) await json(response);
}

export async function unarchiveApplication(
  token: string,
  id: string
): Promise<ApplicationRead> {
  return json(
    await fetch(`${API}/api/applications/${encodeURIComponent(id)}/unarchive`, {
      method: "POST",
      headers: authHeaders(token),
    })
  );
}

/** Pin an application to the sidebar (at the bottom), or take it out. An
 * unpinned application keeps serving; only the sidebar stops listing it
 * (sidebar-pins.md). */
export async function setApplicationPinned(
  token: string,
  id: string,
  pinned: boolean
): Promise<ApplicationRead> {
  return json(
    await fetch(`${API}/api/applications/${encodeURIComponent(id)}/${pinned ? "pin" : "unpin"}`, {
      method: "POST",
      headers: authHeaders(token),
    })
  );
}

/** The sidebar order of the pinned applications, top first. Returns every
 * live application in its new state. */
export async function reorderApplicationPins(
  token: string,
  ids: string[]
): Promise<ApplicationRead[]> {
  return json(
    await fetch(`${API}/api/applications/pin-order`, {
      method: "PUT",
      headers: authHeaders(token),
      body: JSON.stringify({ ids }),
    })
  );
}

/** The create body as callers actually write it. `instructions` and
 * `entrypoint` carry server-side defaults, but openapi-typescript keeps
 * defaulted fields required — so relax exactly those two here rather than
 * making every call site restate them. */
export type NewApplication = Omit<
  ApplicationCreate,
  "instructions" | "entrypoint"
> &
  Partial<Pick<ApplicationCreate, "instructions" | "entrypoint">>;

export async function createApplication(
  token: string,
  body: NewApplication,
  signal: AbortSignal,
): Promise<ApplicationRead> {
  return json(
    await fetch(`${API}/api/applications`, {
      method: "POST",
      headers: authHeaders(token),
      body: JSON.stringify(body),
      signal,
    })
  );
}

export async function fetchApplication(token: string, id: string, signal: AbortSignal): Promise<ApplicationRead | "missing"> {
  const response = await fetch(`${API}/api/applications/${encodeURIComponent(id)}`, { headers: authHeaders(token), signal });
  return response.status === 404 ? "missing" : json(response);
}

export async function updateApplication(
  token: string,
  id: string,
  body: ApplicationUpdate
): Promise<ApplicationRead> {
  return json(
    await fetch(`${API}/api/applications/${encodeURIComponent(id)}`, {
      method: "PATCH",
      headers: authHeaders(token),
      body: JSON.stringify(body),
    })
  );
}

export class InvalidBuildReceipt extends ListWriteError {
  constructor() { super("Build response did not match the target application", "unknown"); }
}

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

const optionalText = (value: unknown) => value == null || typeof value === "string";

function validBackend(value: unknown): boolean {
  if (!isObject(value)) return false;
  const { state, error, port, uptime_s, log_tail } = value;
  return typeof state === "string" && optionalText(error) &&
    (port == null || Number.isInteger(port)) && (uptime_s == null || Number.isFinite(uptime_s)) &&
    (log_tail === undefined || (Array.isArray(log_tail) && log_tail.every(line => typeof line === "string")));
}

// This receipt authorizes both a list update and clearing the submitted draft.
// The builder can already be detached and latest_build may refer to a later input.
function matchesBuild(row: unknown, id: string): row is ApplicationRead {
  if (!isObject(row) || row.id !== id) return false;
  const { latest_build: build, backend, deletion } = row;
  if (!isObject(build) || typeof build.state !== "string" ||
    !["building", "succeeded", "failed", "interrupted", "unconfirmed", "unknown"].includes(build.state) ||
    !optionalText(build.request_id) || !optionalText(build.error)) return false;
  if (backend !== undefined && !validBackend(backend)) return false;
  if (deletion != null && (!isObject(deletion) || (deletion.phase !== "retiring" && deletion.phase !== "files") ||
    typeof deletion.keep_files !== "boolean" || !optionalText(deletion.error))) return false;
  return typeof row.name === "string" && typeof row.description === "string" &&
    typeof row.app_dir === "string" && typeof row.entrypoint === "string" &&
    (row.status === "building" || row.status === "ready" || row.status === "failed") &&
    typeof row.writer_exit_unconfirmed === "boolean" && typeof row.archived === "boolean" &&
    typeof row.pinned === "boolean" && typeof row.created_at === "string" && typeof row.updated_at === "string" &&
    (row.pin_order == null || Number.isInteger(row.pin_order)) &&
    [row.icon, row.icon_src, row.agent_id, row.session_id, row.error, row.last_built_at].every(optionalText);
}

export async function buildApplication(
  token: string,
  id: string,
  prompt: string
): Promise<ApplicationRead> {
  const deadline = new RequestDeadline();
  try {
    const response = fetch(`${API}/api/applications/${encodeURIComponent(id)}/build`, {
      method: "POST",
      headers: authHeaders(token),
      body: JSON.stringify({ prompt }),
      signal: deadline.signal,
    });
    // Validate before RequestDeadline uses null to signal expiry.
    const row = await deadline.wait(response.then(async res => {
      const body = await json<unknown>(res);
      if (!matchesBuild(body, id)) throw new InvalidBuildReceipt();
      return body;
    }));
    if (row === null) throw new ListWriteError("Build response timed out", "unknown");
    return row;
  } catch (error) {
    if (error instanceof SyntaxError) throw new InvalidBuildReceipt();
    throw error;
  } finally {
    deadline.finish();
  }
}

/** URL of an application's entry document. `v` busts the iframe cache on an
 * explicit reload (the server sends no-store, but a same-src assignment
 * wouldn't re-navigate at all). */
export function applicationUrl(id: string, version?: number | string): string {
  const q = version === undefined ? "" : `?v=${encodeURIComponent(String(version))}`;
  return `${API}/apps/${encodeURIComponent(id)}/${q}`;
}
