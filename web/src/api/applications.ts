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
    const row = await deadline.wait(response.then(json<ApplicationRead>));
    if (!row) throw new ListWriteError("Build response timed out or missing", "unknown");
    return row;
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
