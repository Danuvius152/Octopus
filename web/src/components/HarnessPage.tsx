import { accountFetch as fetch } from "../lib/accountFetch";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { components } from "../api/contracts";
import {
  IconCheck,
  IconCopy,
  IconPlus,
  IconRefresh,
  IconX,
} from "@tabler/icons-react";
import {
  useSessionStore,
  type CredentialInfo,
} from "../stores/sessionStore";
import { PageHeader } from "./PageHeader";
import { Button } from "./ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "./ui/dialog";
import { Input } from "./ui/input";
import { Label } from "./ui/label";
import { modelCredentials } from "../lib/modelCredentials";
import { validateClaudeLoginUrl, validateCodexVerificationUrl } from "../lib/externalUrls";
import { RequestDeadline } from "../lib/requestDeadline";
import { useCopyFeedback } from "../hooks/useCopyFeedback";
import { backendLabel, hostNativeSignIn, useBackendCatalog, usesHostNativeSignIn } from "../hooks/useBackendCatalog";

const API = `${window.location.origin}/api/credentials`;

/** Parse a non-OK fetch Response into a short message safe to show the user.
 *
 * If the body is JSON (FastAPI's standard `{detail: ...}` shape), pull
 * `detail`. If it's HTML (Cloudflare 502, nginx error page, etc.), don't
 * dump it into the UI — show the status code with a short hint instead. */
async function friendlyErrorMessage(
  res: Response,
  action: string
): Promise<string> {
  const contentType = res.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    try {
      const body = await res.json();
      const detail = body?.detail;
      if (typeof detail === "string" && detail.trim()) return detail;
      if (Array.isArray(detail) && detail.length) {
        return detail
          .map((d: unknown) => String((d as { msg?: string })?.msg ?? d))
          .join("; ");
      }
    } catch {
      // fall through to status-only message
    }
  }
  if (res.status === 502 || res.status === 504) {
    return (
      `Could not ${action} — the Octopus backend didn't respond in time ` +
      `(${res.status} from gateway). Check the server logs for details.`
    );
  }
  if (res.status === 503) {
    return `Could not ${action} — server unavailable (503). Check the server logs.`;
  }
  return `Could not ${action} — HTTP ${res.status}`;
}

async function postWithDeadline<T>(
  url: string,
  headers: HeadersInit,
  body: unknown,
  action: string,
): Promise<{ ok: true; data: T } | { ok: false; message: string } | { timeout: true }> {
  const deadline = new RequestDeadline();
  try {
    const result = await deadline.wait((async () => {
      const res = await fetch(url, {
        method: "POST",
        headers,
        signal: deadline.signal,
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        return { ok: false as const, message: await friendlyErrorMessage(res, action) };
      }
      return { ok: true as const, data: await res.json() as T };
    })());
    return result ?? { timeout: true };
  } finally {
    deadline.finish();
  }
}

// The credential dialog is a small state machine spanning two backends:
//   choose → (Claude: awaiting_code → submitting) | (Codex: device → polling)
type OAuthRequest = components["schemas"]["OAuthCompleteRequest"];
type FlowState =
  | { kind: "idle" }
  | { kind: "choose" }
  | { kind: "claude_starting" }
  | { kind: "claude_awaiting_code"; loginId: string; deviceUrl: string }
  | { kind: "claude_operation"; loginId: string; request: OAuthRequest | null; phase: "submitting" | "cancelling" | "error"; message?: string }
  | { kind: "claude_result"; message: string; request?: OAuthRequest | null }
  | { kind: "sign_in_result"; backend: "codex" | "claude-code"; credentialId: string | null; phase: "syncing" | "failed" | "missing"; alreadyCompleted?: boolean }
  | { kind: "codex_label" }
  | { kind: "codex_starting" }
  | { kind: "codex_device"; loginId: string; url: string; code: string; observation?: "unconfirmed" | "missing" | "forbidden"; message?: string }
  | { kind: "error"; message: string };

export function HarnessPage({
  onToggleSidebar,
}: {
  onToggleSidebar: () => void;
}) {
  const token = useSessionStore((s) => s.token);
  const accountGeneration = useSessionStore((s) => s.accountGeneration);
  const credentials = useSessionStore((s) => s.credentials);
  const credentialRead = useSessionStore((s) => s.credentialRead);
  // Which agents a credential is bound to — the design puts "in use by Agent"
  // on every card, because that's what makes an expired token urgent.
  const agents = useSessionStore((s) => s.agents);
  const engineRead = useBackendCatalog();
  const engineCatalog = engineRead.status === "ready" ? engineRead.catalog : undefined;

  const [open, setOpen] = useState(false);
  const [flow, setFlow] = useState<FlowState>({ kind: "idle" });
  const [label, setLabel] = useState("");
  const [code, setCode] = useState("");
  const { copied: copiedCode, copy: copyDeviceCode, reset: resetCopiedCode } = useCopyFeedback(1500);
  // Set while re-authorizing an existing credential (harness-credential-reauth.md
  // §5): threads the target id through the login flow so the backend updates
  // that row in place + clears its needs_reconnect flag, instead of minting a
  // new credential and stranding every binding on the dead one.
  const [reauthId, setReauthId] = useState<string | null>(null);
  const viewGeneration = useRef(0);
  useEffect(() => () => { viewGeneration.current++; }, []);

  const beginViewRequest = () => {
    const view = ++viewGeneration.current;
    const account = useSessionStore.getState().accountGeneration;
    return () => viewGeneration.current === view && useSessionStore.getState().accountGeneration === account;
  };

  // Memoized for a stable reference — see the same note in SettingsDialog:
  // rebuilt per render it could not be a declared dependency without the
  // effect below re-firing every render.
  const headers = useMemo(
    () => ({
      "Content-Type": "application/json",
      Authorization: `Bearer ${token}`,
    }),
    [token]
  );

  useEffect(() => {
    void modelCredentials.refresh();
  }, [token, accountGeneration]);

  // ----------------------------------------------------------- open / close

  const openChooser = () => {
    viewGeneration.current++;
    setReauthId(null);
    setLabel("");
    setCode("");
    resetCopiedCode();
    setFlow({ kind: "choose" });
    setOpen(true);
  };

  const returnToChooser = () => {
    if (reauthId !== null) setLabel("");
    setReauthId(null);
    setCode("");
    resetCopiedCode();
    setFlow({ kind: "choose" });
  };

  const closeAndReset = useCallback(() => {
    viewGeneration.current++;
    setOpen(false);
    setLabel("");
    setCode("");
    resetCopiedCode();
    setReauthId(null);
    setFlow({ kind: "idle" });
  }, [resetCopiedCode]);

  useEffect(() => useSessionStore.subscribe((state, before) => {
    if (state.accountGeneration !== before.accountGeneration) closeAndReset();
  }), [closeAndReset]);

  const confirmSignIn = async (backend: "codex" | "claude-code", credentialId: string | null, alreadyCompleted = false) => {
    const current = beginViewRequest();
    const result = { kind: "sign_in_result" as const, backend, credentialId, alreadyCompleted };
    setFlow({ ...result, phase: "syncing" });
    const confirmation = await modelCredentials.loginCompleted();
    if (!current()) return;
    if (confirmation.state === "applied") {
      if (credentialId && useSessionStore.getState().credentials.some((row) => row.id === credentialId)) closeAndReset();
      else setFlow({ ...result, phase: "missing" });
    } else if (confirmation.state === "failed") setFlow({ ...result, phase: "failed" });
  };

  // Re-authorize an existing (expired) credential: jump straight into its
  // backend's login flow with the target id remembered, skipping the chooser.
  const reauthCredential = (c: CredentialInfo) => {
    setReauthId(c.id);
    setLabel(c.label);
    setCode("");
    resetCopiedCode();
    setOpen(true);
    if (c.backend === "claude-code") {
      void startClaudeLogin();
    } else {
      void startCodexLogin(c.id, c.label);
    }
  };

  // --------------------------------------------------------------- Claude OAuth

  const startClaudeLogin = async () => {
    const current = beginViewRequest();
    setFlow({ kind: "claude_starting" });
    try {
      const result = await postWithDeadline<{ login_id: string; device_url: string }>(
        `${API}/oauth/start`,
        headers,
        { backend: "claude-code" },
        "start login",
      );
      if (!current()) return;
      if ("timeout" in result) {
        setFlow({
          kind: "error",
          message: "Starting Claude sign-in timed out after 30 seconds. Refresh credentials before trying again.",
        });
        return;
      }
      if (!result.ok) {
        setFlow({ kind: "error", message: result.message });
        return;
      }
      const body = result.data;
      const safeDeviceUrl = validateClaudeLoginUrl(body.device_url);
      if (!safeDeviceUrl) {
        if (typeof body.login_id === "string" && body.login_id) {
          const cancelled = await postWithDeadline<components["schemas"]["OAuthCancelResponse"]>(
            `${API}/oauth/cancel`,
            headers,
            { login_id: body.login_id },
            "cancel login",
          ).catch(() => null);
          if (!current()) return;
          if (cancelled && !("timeout" in cancelled) && cancelled.ok && cancelled.data.status === "already_completed") {
            await confirmSignIn("claude-code", null, true);
            return;
          }
        }
        if (current()) {
          setFlow({
            kind: "error",
            message: "Invalid Claude sign-in URL returned by server. Close or go back to try again.",
          });
        }
        return;
      }
      setFlow({
        kind: "claude_awaiting_code",
        loginId: body.login_id,
        deviceUrl: safeDeviceUrl,
      });
    } catch (e) {
      if (current()) setFlow({ kind: "error", message: String(e) });
    }
  };

  const completeClaudeLogin = async (request: OAuthRequest) => {
    const current = beginViewRequest();
    const operation = { kind: "claude_operation" as const, loginId: request.login_id, request };
    setFlow({ ...operation, phase: "submitting" });
    try {
      const result = await postWithDeadline<CredentialInfo>(
        `${API}/oauth/complete`,
        headers,
        request,
        "complete login",
      );
      if (!current()) return;
      if ("timeout" in result) {
        setFlow({
          ...operation,
          phase: "error",
          message: "Completing sign-in timed out after 30 seconds. Sign-in outcome is unknown; refresh credentials, wait again, or cancel.",
        });
        return;
      }
      if (!result.ok) {
        setFlow({ ...operation, phase: "error", message: result.message });
        return;
      }
      await confirmSignIn("claude-code", result.data.id);
    } catch (e) {
      if (current()) setFlow({ ...operation, phase: "error", message: String(e) });
    }
  };

  const submitCode = () => {
    if (flow.kind !== "claude_awaiting_code" || !label.trim() || !code.trim()) return;
    void completeClaudeLogin({ login_id: flow.loginId, code: code.trim(), label: label.trim(), credential_id: reauthId });
  };

  const cancelClaudeLogin = async () => {
    if (flow.kind !== "claude_awaiting_code" && flow.kind !== "claude_operation") return;
    const current = beginViewRequest();
    const operation = { kind: "claude_operation" as const, loginId: flow.loginId,
      request: flow.kind === "claude_operation" ? flow.request : null };
    setFlow({ ...operation, phase: "cancelling" });
    try {
      const response = await postWithDeadline<components["schemas"]["OAuthCancelResponse"]>(
        `${API}/oauth/cancel`,
        headers,
        { login_id: operation.loginId },
        "cancel login",
      );
      if (!current()) return;
      if ("timeout" in response) {
        setFlow({
          ...operation,
          phase: "error",
          message: "Cancelling sign-in timed out after 30 seconds. Cancellation outcome is unknown.",
        });
        return;
      }
      if (!response.ok) throw new Error(response.message);
      const result = response.data;
      if (result.status === "already_completed") await confirmSignIn("claude-code", null, true);
      else if (result.status === "already_failed") {
        setFlow({
          kind: "claude_result",
          message: operation.request ? "Sign-in failed. Select Wait again to see the original error." : "Sign-in failed.",
          request: operation.request,
        });
      } else if (result.status === "cancelled") setFlow({ kind: "claude_result", message: "Sign-in cancelled." });
      else throw new Error("Login cancellation was not confirmed.");
    } catch (error) {
      if (current()) setFlow({ ...operation, phase: "error", message: String(error) });
    }
  };

  // --------------------------------------------------------------- Codex device

  const startCodexLogin = async (
    reauthCredentialId?: string,
    labelOverride?: string
  ) => {
    const effectiveLabel = (labelOverride ?? label).trim();
    if (!effectiveLabel) {
      setFlow({ kind: "error", message: "A label is required" });
      return;
    }
    const current = beginViewRequest();
    setFlow({ kind: "codex_starting" });
    try {
      const result = await postWithDeadline<{ login_id: string }>(
        `${API}/codex/start`,
        headers,
        {
          label: effectiveLabel,
          reauth_credential_id: reauthCredentialId ?? null,
        },
        "start Codex sign-in",
      );
      if (!current()) return;
      if ("timeout" in result) {
        setFlow({
          kind: "error",
          message: "Starting Codex sign-in timed out after 30 seconds. Refresh credentials before trying again.",
        });
        return;
      }
      if (!result.ok) {
        setFlow({ kind: "error", message: result.message });
        return;
      }
      // `start` returns immediately; the URL + code arrive via status polling.
      setFlow({ kind: "codex_device", loginId: result.data.login_id, url: "", code: "" });
    } catch (e) {
      if (current()) setFlow({ kind: "error", message: String(e) });
    }
  };

  // While the Codex device step is showing, poll the login status until Codex
  // reports the browser authorization completed (or failed).
  const flowKind = flow.kind;
  const codexLoginId = flow.kind === "codex_device" ? flow.loginId : null;
  const codexCode = flow.kind === "codex_device" ? flow.code : null;
  const codexObservation = flow.kind === "codex_device" ? flow.observation : undefined;
  useEffect(() => {
    resetCopiedCode();
  }, [flowKind, codexLoginId, codexCode, resetCopiedCode]);
  useEffect(() => {
    if (flowKind !== "codex_device" || !codexLoginId || codexObservation) return;
    let cancelled = false;
    const view = viewGeneration.current;
    const account = useSessionStore.getState().accountGeneration;
    const current = () => !cancelled && viewGeneration.current === view && useSessionStore.getState().accountGeneration === account;
    let timer: ReturnType<typeof setTimeout>;
    let reading: AbortController | null = null;
    let failureDeadline: number | null = null;
    const stop = (observation: "unconfirmed" | "missing" | "forbidden", message: string) => {
      if (current()) setFlow(previous => previous.kind === "codex_device" && previous.loginId === codexLoginId
        ? { ...previous, observation, message } : previous);
    };
    const unavailable = () => stop("unconfirmed", "Codex sign-in is temporarily unconfirmed. You can continue querying this sign-in.");
    const readStatus = async (deadline: number) => {
      const controller = new AbortController();
      reading = controller;
      const cancelled = new Promise<never>((_resolve, reject) => {
        controller.signal.addEventListener("abort", () => reject(controller.signal.reason), { once: true });
      });
      const timeout = setTimeout(() => controller.abort(new DOMException("Codex status read timed out", "TimeoutError")), Math.max(0, deadline - Date.now()));
      try {
        return await Promise.race([cancelled, (async () => {
          const response = await fetch(`${API}/codex/${encodeURIComponent(codexLoginId)}/status`, { headers, signal: controller.signal });
          if ([401, 403, 404].includes(response.status)) return { http: response.status };
          if (!response.ok) throw new Error(`Could not read Codex sign-in (HTTP ${response.status}).`);
          const body: components["schemas"]["CodexLoginStatusResponse"] = await response.json();
          if (!body || !["pending", "success", "error", "cancelled"].includes(body.state) ||
              [body.verification_url, body.user_code, body.message].some(value => value != null && typeof value !== "string") ||
              body.credential != null && typeof body.credential.id !== "string") throw new Error("Invalid Codex sign-in status");
          return { body };
        })()]);
      } finally {
        clearTimeout(timeout);
        if (reading === controller) reading = null;
        controller.abort();
      }
    };
    const poll = async () => {
      if (!current()) return;
      const started = Date.now();
      if (failureDeadline !== null && started >= failureDeadline) { unavailable(); return; }
      try {
        const result = await readStatus(Math.min(started + 30_000, failureDeadline ?? Infinity));
        if (!current()) return;
        if ("http" in result) {
          if (result.http === 404) stop("missing", "The original Codex sign-in status is no longer available. Refresh current credentials or start a new sign-in.");
          else stop("forbidden", result.http === 401 ? "Authentication is required to observe this Codex sign-in." : "You do not have permission to observe this Codex sign-in.");
          return;
        }
        {
          const { body } = result;
          if (body.state === "success") {
            await confirmSignIn("codex", body.credential?.id ?? null);
            return;
          }
          if (body.state === "error" || body.state === "cancelled") {
            setFlow({
              kind: "error",
              message: body.message || "Codex sign-in did not complete.",
            });
            return;
          }
          // Only a complete, valid pending body ends the continuous fault segment.
          failureDeadline = null;
          // Still pending — surface the URL + code as soon as codex emits them.
          if (body.verification_url) {
            const safeVerificationUrl = validateCodexVerificationUrl(body.verification_url);
            if (!safeVerificationUrl) {
              const cancelDeadline = new RequestDeadline();
              void cancelDeadline.wait(fetch(`${API}/codex/cancel`, {
                method: "POST",
                headers,
                signal: cancelDeadline.signal,
                body: JSON.stringify({ login_id: codexLoginId }),
              })).catch(() => null).finally(() => cancelDeadline.finish());
              if (current()) {
                setFlow({
                  kind: "error",
                  message: "Invalid Codex sign-in URL returned by server. Close or go back to try again.",
                });
              }
              return;
            }
            if (body.user_code) {
              setFlow(previous => previous.kind === "codex_device" && previous.loginId === codexLoginId
                ? { ...previous, url: safeVerificationUrl, code: body.user_code! } : previous);
            }
          }
        }
      } catch {
        if (!current()) return;
        failureDeadline ??= started + 30_000;
        if (Date.now() >= failureDeadline) { unavailable(); return; }
      }
      if (current()) timer = setTimeout(poll, Math.min(2000, failureDeadline === null ? Infinity : Math.max(0, failureDeadline - Date.now())));
    };
    // Poll quickly at first so the code appears promptly, then settle to 2s.
    timer = setTimeout(poll, 600);
    return () => {
      cancelled = true;
      clearTimeout(timer);
      reading?.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [flowKind, codexLoginId, codexObservation]);

  const cancelInflightLogin = async () => {
    if (flow.kind === "codex_device") {
      const deadline = new RequestDeadline();
      try {
        await deadline.wait(
          fetch(`${API}/codex/cancel`, {
            method: "POST",
            headers,
            signal: deadline.signal,
            body: JSON.stringify({ login_id: flow.loginId }),
          }),
        );
      } catch {
        // best-effort
      } finally {
        deadline.finish();
      }
    }
  };

  const handleOpenChange = (next: boolean) => {
    if (!next) {
      void cancelInflightLogin();
      closeAndReset();
    } else {
      setOpen(true);
    }
  };

  // --------------------------------------------------------------- Delete

  // --------------------------------------------------------------- Render

  const brokenCount = credentials.filter(
    (c) => c.needs_reconnect
  ).length;
  const agentsUsing = (credentialId: string) =>
    agents.filter((a) => a.credential_id === credentialId).map((a) => a.name);

  const safeCodexUrl = flow.kind === "codex_device" ? validateCodexVerificationUrl(flow.url) : null;
  const safeClaudeUrl = flow.kind === "claude_awaiting_code" ? validateClaudeLoginUrl(flow.deviceUrl) : null;

  return (
    <div className="harness-page flex min-h-0 flex-1 flex-col">
      <PageHeader
        crumbs={["Harness"]}
        meta={
          <>
            {credentials.length} engine credential
            {credentials.length === 1 ? "" : "s"}
            {brokenCount > 0 && ` · ${brokenCount} needs reconnect`}
          </>
        }
        onToggleSidebar={onToggleSidebar}
        actions={
          <Button className="btn-credential-add" size="sm" onClick={openChooser}>
            + Connect engine
          </Button>
        }
      />

      <div className="page-body">
        {credentialRead.error && <div role="alert" className="mb-4 text-sm text-destructive">
          Credential list is not synchronized. {credentialRead.error}
          <Button variant="outline" size="sm" onClick={() => void modelCredentials.refresh()}>Refresh credential list</Button>
        </div>}
        <div className="credential-list flex flex-col gap-3.5">
          {engineCatalog?.supported.filter((kind) => usesHostNativeSignIn(kind, engineCatalog)).map((kind) => (
            <div key={kind} className="card px-5 py-4">
              <h2 className="text-sm font-semibold">{backendLabel(kind, engineCatalog)}</h2>
              <p className="text-xs text-muted-foreground">
                {engineCatalog.available.includes(kind) ? "CLI detected." : "CLI not detected."} {hostNativeSignIn}
              </p>
            </div>
          ))}
          {credentials.map((c) => {
            const broken = c.needs_reconnect;
            const users = agentsUsing(c.id);
            return (
              <div
                key={c.id}
                className={`credential-item group card px-5 py-4 ${
                  broken ? "border-warn-border bg-warn-bg/40" : ""
                }`}
              >
                <div className="flex items-start gap-3.5">
                  <span
                    className={`tile tile-lg credential-badge backend-${c.backend} ${
                      c.backend === "claude-code" ? "tile-warm" : "tile-blue"
                    }`}
                  >
                    {c.backend === "claude-code" ? "◲" : "◼"}
                  </span>
                  <div className="min-w-0 flex-1">
                    <div className="credential-label truncate text-[15px] font-semibold text-gray-950">
                      {c.label}
                    </div>
                    <div className="mt-1 font-mono text-[11.5px] text-gray-700">
                      {c.backend === "claude-code" ? "Claude Code" : "Codex"} ·{" "}
                      {c.auth_type === "oauth" ? "OAuth authorization" : "API key"}
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-2.5">
                    {broken ? (
                      <>
                        <span
                          className="pill pill-warn credential-badge auth-expired"
                          title={
                            c.last_refresh_error_code
                              ? `Sign-in invalid (${c.last_refresh_error_code})`
                              : "Sign-in invalid"
                          }
                        >
                          token expired
                        </span>
                        <button
                          className="btn-credential-reauth pill bg-warn text-white"
                          onClick={() => reauthCredential(c)}
                          title="Re-authorize this credential"
                        >
                          Re-authorize →
                        </button>
                      </>
                    ) : (
                      <span className="pill pill-success">
                        <span className="dot" />
                        Connected
                      </span>
                    )}
                    <button
                      className="btn-delete inline-flex size-8 items-center justify-center rounded-lg text-gray-600 opacity-0 transition-opacity hover:bg-danger-bg hover:text-destructive group-hover:opacity-100"
                      onClick={() => void modelCredentials.remove(c.id)}
                      title="Delete credential"
                      aria-label={`Delete ${c.label}`}
                    >
                      <IconX size={15} />
                    </button>
                  </div>
                </div>

                <div className="mt-4 flex flex-wrap items-baseline gap-x-10 gap-y-2 border-t border-gray-300 pt-3.5">
                  <div>
                    <div className="font-mono text-[11px] text-gray-700">
                      in use by Agent
                    </div>
                    <div className="mt-1 text-[13px] text-gray-900">
                      {users.length ? users.join(" · ") : "—"}
                    </div>
                  </div>
                  {broken && users.length > 0 && (
                    <div className="ml-auto text-[12.5px] text-warn-foreground">
                      ⚠ {users.length} agent{users.length === 1 ? "" : "s"} can't
                      start new sessions
                    </div>
                  )}
                </div>
              </div>
            );
          })}

          {credentials.length === 0 && (
            <button
              type="button"
              className="btn-credential-add-card flex min-h-[120px] flex-col items-center justify-center gap-2.5 rounded-xl border border-dashed border-gray-400 text-gray-700 transition-colors hover:border-primary-200 hover:text-primary"
              onClick={openChooser}
            >
              <span className="inline-flex size-8 items-center justify-center rounded-lg bg-gray-100">
                <IconPlus size={16} />
              </span>
              <span className="text-[13px]">
                Sign in to Claude Code or Codex
              </span>
            </button>
          )}
        </div>

        <div className="mt-5 flex items-start gap-3 rounded-xl border border-primary-100 bg-primary-50/60 px-5 py-4">
          <span className="tile tile-lg bg-primary text-white">
            <IconRefresh size={15} />
          </span>
          <p className="text-[13px] leading-relaxed text-gray-900">
            <span className="font-semibold text-primary">
              Engines are decoupled from agents.
            </span>{" "}
            Change an agent's default engine for new conversations. Existing sessions keep their engine and history.
          </p>
        </div>
      </div>

      <Dialog open={open} onOpenChange={handleOpenChange}>
        <DialogContent className="credential-dialog">
          <DialogHeader>
            <DialogTitle>
              {flow.kind === "codex_label" ||
              flow.kind === "codex_starting" ||
              flow.kind === "codex_device" || flow.kind === "sign_in_result" && flow.backend === "codex"
                ? "Sign in with Codex"
                : flow.kind === "choose"
                ? "Add a credential"
                : "Sign in with Claude Code"}
            </DialogTitle>
            <DialogDescription>
              {flow.kind === "choose"
                ? "Connect an AI backend so its sessions can authenticate."
                : flow.kind === "codex_label" ||
                  flow.kind === "codex_starting" ||
                  flow.kind === "codex_device" || flow.kind === "sign_in_result" && flow.backend === "codex"
                ? "Authorize Octopus with your ChatGPT account on any device."
                : "Octopus stores the resulting long-lived API key encrypted at rest."}
            </DialogDescription>
          </DialogHeader>

          {/* Step 0 — choose backend */}
          {flow.kind === "choose" && (
            <div className="credential-choose grid grid-cols-2 gap-3">
              <button
                type="button"
                className="btn-choose-claude flex flex-col items-start gap-1 rounded-lg border border-border p-4 text-left hover:border-primary/60 hover:bg-accent/40 transition-colors"
                onClick={startClaudeLogin}
              >
                <span className="text-sm font-semibold text-foreground">
                  Claude Code
                </span>
                <span className="text-xs text-muted-foreground">
                  Sign in with Anthropic (OAuth). Re-authorizing an API key converts its saved authorization and keeps its bindings.
                </span>
              </button>
              <button
                type="button"
                className="btn-choose-codex flex flex-col items-start gap-1 rounded-lg border border-border p-4 text-left hover:border-primary/60 hover:bg-accent/40 transition-colors"
                onClick={() => setFlow({ kind: "codex_label" })}
              >
                <span className="text-sm font-semibold text-foreground">
                  Codex
                </span>
                <span className="text-xs text-muted-foreground">
                  Sign in with ChatGPT (device code).
                </span>
              </button>
            </div>
          )}

          {(flow.kind === "claude_starting" ||
            flow.kind === "codex_starting") && (
            <div className="text-sm text-muted-foreground">
              {flow.kind === "codex_starting"
                ? "Asking Codex for a device code…"
                : "Preparing OAuth login…"}
            </div>
          )}

          {/* Codex — collect a label before starting (needed at sign-in time) */}
          {flow.kind === "codex_label" && (
            <div className="space-y-3">
              <div className="space-y-1.5">
                <Label htmlFor="codex-label">Label</Label>
                <Input
                  id="codex-label"
                  placeholder="e.g. ChatGPT Plus"
                  value={label}
                  onChange={(e) => setLabel(e.target.value)}
                  autoFocus
                />
              </div>
            </div>
          )}

          {/* Codex — waiting on codex to fetch the device code */}
          {flow.kind === "codex_device" && !flow.observation && !flow.url && (
            <div className="flex items-center gap-2 text-sm text-muted-foreground">
              <span className="inline-block size-2 rounded-full bg-primary animate-pulse" />
              Asking Codex for a device code…
            </div>
          )}

          {/* Codex — device code displayed; polling for authorization */}
          {flow.kind === "codex_device" && safeCodexUrl && (
            <div className="space-y-4">
              <div>
                <div className="text-sm text-foreground mb-2">
                  <span className="font-semibold">Step 1.</span> Open this link
                  and sign in to ChatGPT:
                </div>
                <a
                  className="codex-device-url block break-all rounded-md border border-dashed border-border bg-muted/40 px-3 py-2 text-xs font-mono text-primary hover:underline"
                  href={safeCodexUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {safeCodexUrl}
                </a>
              </div>
              <div>
                <div className="text-sm text-foreground mb-2">
                  <span className="font-semibold">Step 2.</span> Enter this
                  one-time code:
                </div>
                <div className="flex items-center gap-2">
                  <code className="codex-user-code flex-1 rounded-md border border-border bg-input px-3 py-2 text-center text-lg font-mono font-semibold tracking-widest text-foreground">
                    {flow.code}
                  </code>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="btn-copy-code"
                    aria-label={copiedCode ? "Copied code" : "Copy code"}
                    onClick={() => {
                      void copyDeviceCode(flow.code);
                    }}
                  >
                    {copiedCode ? <IconCheck size={16} /> : <IconCopy size={16} />}
                  </Button>
                </div>
              </div>
              {!flow.observation && <div className="flex items-center gap-2 text-sm text-muted-foreground">
                <span className="inline-block size-2 rounded-full bg-primary animate-pulse" />
                Waiting for you to authorize in the browser…
              </div>}
            </div>
          )}

          {flow.kind === "codex_device" && flow.observation && <div className="space-y-3">
            <p role="alert" className="text-sm text-destructive">{flow.message}</p>
            <div className="flex flex-wrap gap-2">
              {flow.observation === "unconfirmed" && <Button variant="outline" onClick={() => setFlow({ ...flow, observation: undefined, message: undefined })}>
                Continue querying this sign-in
              </Button>}
              <Button variant="outline" onClick={() => void modelCredentials.refresh()}>Refresh current credentials</Button>
              <Button variant="outline" onClick={() => setFlow({ kind: "codex_label" })}>Start a new Codex sign-in</Button>
            </div>
          </div>}

          {/* Claude — paste the code from the callback page */}
          {flow.kind === "claude_awaiting_code" && (
            <div className="space-y-4">
              <div>
                <div className="text-sm text-foreground mb-2">
                  <span className="font-semibold">Step 1.</span>{" "}
                  Open this URL, sign in, then copy the code shown.
                </div>
                {safeClaudeUrl && (
                  <a
                    className="credential-device-url block break-all rounded-md border border-dashed border-border bg-muted/40 px-3 py-2 text-xs font-mono text-primary hover:underline"
                    href={safeClaudeUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    {safeClaudeUrl}
                  </a>
                )}
              </div>

              <div>
                <div className="text-sm text-foreground mb-2">
                  <span className="font-semibold">Step 2.</span>{" "}
                  Name this account and paste the code:
                </div>
                <div className="space-y-3">
                  <div className="space-y-1.5">
                    <Label htmlFor="cred-label">Label</Label>
                    <Input
                      id="cred-label"
                      placeholder="e.g. Personal"
                      value={label}
                      onChange={(e) => setLabel(e.target.value)}
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="cred-code">Code from browser</Label>
                    <Input
                      id="cred-code"
                      placeholder="paste here"
                      value={code}
                      onChange={(e) => setCode(e.target.value)}
                    />
                  </div>
                </div>
              </div>
            </div>
          )}

          {flow.kind === "claude_operation" && flow.phase !== "error" && (
            <div className="text-sm text-muted-foreground">
              {flow.phase === "cancelling" ? "Waiting for the sign-in cancellation result…" : "Completing sign-in…"}
            </div>
          )}

          {(flow.kind === "error" || flow.kind === "claude_operation" && flow.phase === "error") && (
            <div className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive">
              {flow.message}
            </div>
          )}
          {flow.kind === "claude_result" && <p role="status" className="text-sm">{flow.message}</p>}
          {flow.kind === "sign_in_result" && <p role="status" className="text-sm">
            {flow.phase === "syncing" ? "Sign-in completed. Confirming the credential list…"
              : flow.phase === "failed" ? "Sign-in completed; credential list is not synchronized."
              : flow.alreadyCompleted ? "Sign-in already completed. Check the credential list for current availability."
              : "Sign-in completed, but this result is no longer in your credential list."}
          </p>}

          <DialogFooter>
            {(flow.kind === "sign_in_result" && flow.phase === "failed"
              || flow.kind === "error"
              || flow.kind === "claude_operation" && flow.phase === "error") && (
              <Button
                variant="outline"
                onClick={() => {
                  if (flow.kind === "sign_in_result") {
                    void confirmSignIn(flow.backend, flow.credentialId, flow.alreadyCompleted);
                  } else {
                    void modelCredentials.refresh();
                  }
                }}
              >
                Refresh credential list
              </Button>
            )}
            {flow.kind === "error" && (
              <Button variant="outline" onClick={returnToChooser}>
                Back
              </Button>
            )}
            <Button variant="ghost" onClick={() => handleOpenChange(false)}>
              Close
            </Button>
            {(flow.kind === "claude_awaiting_code" || flow.kind === "claude_operation") && (
              <Button variant="outline" onClick={() => void cancelClaudeLogin()}
                disabled={flow.kind === "claude_operation" && flow.phase === "cancelling"}>
                Cancel sign-in
              </Button>
            )}
            {(flow.kind === "claude_result" || flow.kind === "claude_operation" && flow.phase === "error") && flow.request && (
              <Button onClick={() => { if (flow.request) void completeClaudeLogin(flow.request); }}>Wait again</Button>
            )}
            {flow.kind === "codex_label" && (
              <Button
                className="btn-codex-start"
                onClick={() => startCodexLogin(reauthId ?? undefined)}
                disabled={!label.trim()}
              >
                Continue
              </Button>
            )}
            {flow.kind === "claude_awaiting_code" && (
              <Button
                className="btn-cred-submit"
                onClick={submitCode}
                disabled={!label.trim() || !code.trim()}
              >
                Finish sign-in
              </Button>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
