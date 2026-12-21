import { accountFetch as fetch } from "../lib/accountFetch";
import { useCallback, useEffect, useId, useRef, useState, type SetStateAction } from "react";
import { useSessionStore, type AttachmentMetadata } from "../stores/sessionStore";
import { MAX_ATTACHMENTS_PER_MESSAGE } from "../lib/chatSnapshot";

export { MAX_ATTACHMENTS_PER_MESSAGE };
const MAX_FILE_BYTES = 25 * 1024 * 1024;

export interface PendingAttachment {
  uid: string;
  file: File;
  ownerSessionId: string | null;
  generation: number;
  status: "uploading" | "ready" | "error" | "paused";
  meta?: AttachmentMetadata;
  error?: string;
}

interface RejectedFile { name: string; reason: string }

function uploadState(file: File, ownerSessionId: string | null, generation: number) {
  const error = file.size === 0 ? "The file is empty" : file.size > MAX_FILE_BYTES ? "The file exceeds 25 MB" : undefined;
  return { ownerSessionId, generation, status: error ? "error" as const : "uploading" as const, meta: undefined, error };
}

/** A File is the draft; an upload ID belongs to one session and attempt. */
export function useDraftAttachments(selectedSessionId: string | null, onEdit?: () => void,
  recoverySessionId?: string, restorePending = false) {
  // These handles identify Files only within this draft, never wire requests.
  const scope = useId();
  const sequence = useRef(0);
  const [draft, setDraft] = useState<{ owner: string | null; bound: boolean; attachments: PendingAttachment[]; rejected: RejectedFile[] }>(
    { owner: selectedSessionId, bound: false, attachments: [], rejected: [] });
  // A late receipt can spend the recovery source while newer Files still
  // belong to its conversation. Ordinary shared Files follow navigation.
  const bound = Boolean((recoverySessionId || draft.bound) && (draft.attachments.length || draft.rejected.length));
  // Keep the selection local to its writer until the tab's draft is known.
  const activeSessionId = recoverySessionId ?? (bound || restorePending && draft.attachments.length ? draft.owner : selectedSessionId);
  if (draft.owner !== activeSessionId) {
    // Adjust derived state before React commits the new session. Uploads
    // belong in the effect; the synchronous owner transition does not.
    setDraft({ owner: activeSessionId, bound, rejected: draft.rejected, attachments: draft.attachments.map((file) => ({
      ...file, ...uploadState(file.file, activeSessionId, file.generation + 1),
      ...(file.status === "paused" && { status: "paused" as const }),
    })) });
  } else if (bound !== draft.bound) setDraft({ ...draft, bound });
  const attachments = draft.attachments;
  const setAttachments = useCallback((update: SetStateAction<PendingAttachment[]>) => {
    setDraft((current) => ({ ...current, attachments: typeof update === "function" ? update(current.attachments) : update }));
  }, []);
  const requests = useRef(new Map<string, { owner: string; generation: number; controller: AbortController }>());

  useEffect(() => {
    for (const [uid, request] of requests.current) {
      if (!attachments.some((file) => file.uid === uid && file.generation === request.generation &&
          file.ownerSessionId === request.owner) || request.owner !== activeSessionId) {
        request.controller.abort();
        requests.current.delete(uid);
      }
    }
    if (!activeSessionId || restorePending) return;
    for (const file of attachments) {
      if (file.ownerSessionId !== activeSessionId || file.status !== "uploading" || requests.current.has(file.uid)) continue;
      const owner = activeSessionId;
      const { generation } = file;
      const controller = new AbortController();
      const captured = { owner, generation, controller };
      requests.current.set(file.uid, captured);
      const form = new FormData();
      form.append("file", file.file, file.file.name);
      const update = (state: Partial<PendingAttachment>) => setAttachments((current) => current.map((item) =>
        item.uid === file.uid && item.ownerSessionId === owner && item.generation === generation
          ? { ...item, ...state } : item));
      void fetch(`${window.location.origin}/api/sessions/${encodeURIComponent(owner)}/attachments`, {
        method: "POST", headers: { Authorization: `Bearer ${useSessionStore.getState().token}` },
        body: form, signal: controller.signal,
      }).then(async (response) => {
        if (!response.ok) throw new Error((await response.text()) || `upload failed (${response.status})`);
        const meta = await response.json() as AttachmentMetadata;
        if (!controller.signal.aborted) update({ status: "ready", meta });
      }).catch((error: unknown) => {
        if (!controller.signal.aborted) update({ status: "error", error: error instanceof Error ? error.message : "Upload failed" });
      }).finally(() => {
        if (requests.current.get(file.uid) === captured) requests.current.delete(file.uid);
      });
    }
  }, [activeSessionId, attachments, setAttachments, restorePending]);

  useEffect(() => {
    const pending = requests.current;
    return () => {
      for (const request of pending.values()) request.controller.abort();
      pending.clear();
    };
  }, []);

  const beginEdit = useCallback(() => {
    onEdit?.();
    if (activeSessionId !== selectedSessionId) {
      setDraft({ owner: selectedSessionId, bound: false, attachments: [], rejected: [] });
    }
  }, [activeSessionId, selectedSessionId, onEdit]);
  const selectFiles = useCallback((files: File[], restoreTarget?: string) => {
    const incoming = files.map((file) => ({ uid: `${scope}-${++sequence.current}`, file }));
    setDraft((previous) => {
      // Old receipts outlive the render that selected their Files. Recovery
      // replaces the owner and all handles together, even for the same File.
      const current = restoreTarget === undefined ? previous :
        { owner: restoreTarget, bound: false, attachments: [], rejected: [] };
      if (current.owner === null) return current;
      const remaining = Math.max(0, MAX_ATTACHMENTS_PER_MESSAGE - current.attachments.length);
      return { ...current, rejected: [...current.rejected, ...files.slice(remaining).map((file) => ({
        name: file.name, reason: `At most ${MAX_ATTACHMENTS_PER_MESSAGE} attachments per message`,
      }))], attachments: [
        ...current.attachments, ...incoming.slice(0, remaining).map(({ uid, file }): PendingAttachment => ({
          uid, file, ...uploadState(file, current.owner, 1),
        })),
      ] };
    });
  }, [scope]);
  const addFiles = useCallback((files: File[]) => {
    if (!files.length) return;
    beginEdit();
    selectFiles(files);
  }, [selectFiles, beginEdit]);
  const removeAttachment = useCallback((uid: string) => {
    beginEdit();
    setAttachments((current) => current.filter((file) => file.uid !== uid));
  }, [beginEdit, setAttachments]);
  const retryAttachment = useCallback((uid: string) => {
    setAttachments((current) => current.map((file) => file.uid !== uid ? file : {
      ...file, ...uploadState(file.file, file.ownerSessionId, file.generation + 1),
    }));
  }, [setAttachments]);
  const pauseUploads = useCallback(() => {
    setAttachments(files => files.map(file => file.status === "uploading" ? { ...file, status: "paused" } : file));
  }, [setAttachments]);
  const restoreAttachments = useCallback((target: string, files: File[]) => {
    onEdit?.();
    selectFiles(files, target);
  }, [selectFiles, onEdit]);
  const dismissRejectedFiles = useCallback(() => setDraft((current) => ({ ...current, rejected: [] })), []);
  const clearAttachments = useCallback(() => setDraft((current) => ({ ...current, attachments: [], rejected: [] })), []);
  const unready = draft.rejected.length > 0 || attachments.some((file) => file.ownerSessionId !== activeSessionId || file.status !== "ready" || !file.meta);
  const readyIds = attachments.filter((file) => file.ownerSessionId === activeSessionId && file.status === "ready" && file.meta)
    .map((file) => file.meta!.id);
  return { owner: activeSessionId, attachments, rejectedFiles: draft.rejected, dismissRejectedFiles, addFiles, removeAttachment, retryAttachment,
    restoreAttachments, pauseUploads, clearAttachments, unready, readyIds };
}
