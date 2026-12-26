import { useCallback, useEffect, useId, useMemo, useState, useSyncExternalStore, type ClipboardEventHandler, type KeyboardEvent, type ReactNode, type RefObject } from "react";
import { IconArrowUp, IconClock, IconCornerUpRight, IconInfoCircle, IconPaperclip, IconPlayerStop } from "@tabler/icons-react";
import type { useComposerHistory } from "../hooks/useComposerHistory";
import { caretWantsHistory } from "../lib/composerHistory";
import { composerCommand, isImeComposing } from "../lib/composerKeys";
import { inputHints, reasonHints, type DispatchState } from "../lib/sessionDispatch";
import { wikiMaintenanceIntent, wikiRewriteHint } from "../lib/wikiComposer";
import type { TextDraft } from "../lib/textDrafts";
import { useSessionStore } from "../stores/sessionStore";
import { filterSlashCommands, SlashCommandMenu, type SlashCommand } from "./SlashCommandMenu";
import { Button } from "./ui/button";

export interface ComposerEditor {
  draft: TextDraft;
  textarea: RefObject<HTMLTextAreaElement | null>;
  history: ReturnType<typeof useComposerHistory>;
  edit: (text: string) => void;
  send: () => void;
  stop: (sessionId: string, displayed: DispatchState, accountGeneration: number) => void;
  attach: () => void;
  paste: ClipboardEventHandler<HTMLTextAreaElement>;
  canAttach: boolean;
  uploadPending: boolean;
  recoveryBlocked: boolean;
  hasAttachments: boolean;
}

const noDraftSubscription = () => () => {};

// Read the actual device capabilities when a hardware keyboard sends Enter.
function isTouchDevice() { return typeof window !== "undefined" && (window.matchMedia?.("(hover: none)").matches ?? false); }

export function ChatComposer({ sessionId, editor, contextMeter, running, children }: {
  sessionId: string;
  editor?: ComposerEditor;
  contextMeter: ReactNode;
  running: boolean;
  children?: ReactNode;
}) {
  const dispatch = useSessionStore((state) => state.dispatchStates[sessionId]);
  const account = useSessionStore((state) => state.accountGeneration);
  const target = editor && dispatch?.stop_target;
  const interrupt = editor?.stop;
  const stop = useCallback(() => {
    const state = useSessionStore.getState();
    if (target && state.mainView === "chat" && state.activeSessionId === sessionId && account === state.accountGeneration) {
      interrupt?.(sessionId, dispatch, account);
    }
  }, [account, dispatch, interrupt, sessionId, target]);
  useEffect(() => {
    if (!target) return;
    const onEsc = (event: globalThis.KeyboardEvent) => {
      if (event.key !== "Escape" || event.repeat || event.defaultPrevented || isImeComposing(event)) return;
      const field = event.target;
      if (field instanceof HTMLElement && (field.isContentEditable || field.closest("input, select, [role=dialog]") ||
          field.tagName === "TEXTAREA" && !field.closest(".chat-input-bar"))) return;
      if (useSessionStore.getState().mainView !== "chat" || useSessionStore.getState().viewer !== null) return;
      event.preventDefault();
      stop();
    };
    window.addEventListener("keydown", onEsc);
    return () => window.removeEventListener("keydown", onEsc);
  }, [stop, target]);
  const dispatchPaused = dispatch?.paused;
  const draft = editor?.draft;
  const readText = useCallback(() => draft?.store.getState().text ?? "", [draft]);
  const input = useSyncExternalStore(draft?.store.subscribe ?? noDraftSubscription, readText);
  const [slashIndex, setSlashIndex] = useState(0);
  const [slashDismissed, setSlashDismissed] = useState(false);
  const hintId = useId();
  const [showHint, setShowHint] = useState(false);
  const slashCommands = useMemo(() => filterSlashCommands(input), [input]);
  const showSlashMenu = slashCommands.length > 0 && !slashDismissed;

  const dismissOverlay = useCallback((returnFocusTo?: HTMLTextAreaElement | null) => {
    if (showHint) {
      setShowHint(false);
    } else {
      setSlashDismissed(true);
      returnFocusTo?.focus();
    }
  }, [showHint]);
  // Consume Escape from the editor and menu before other document listeners.
  const onOverlayKeyDown = (event: KeyboardEvent) => {
    if ((!showHint && !showSlashMenu) || event.key !== "Escape" || event.defaultPrevented || isImeComposing(event.nativeEvent)) return;
    event.preventDefault();
    event.stopPropagation();
    if (!event.repeat) dismissOverlay(editor?.textarea.current);
  };
  // Hover can leave focus elsewhere. Handle unclaimed Escape before the window listener can stop the turn.
  useEffect(() => {
    if (!showHint && !showSlashMenu) return;
    const dismiss = (event: globalThis.KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || isImeComposing(event)) return;
      if (event.repeat) return;
      const state = useSessionStore.getState();
      if (state.mainView !== "chat" || state.viewer !== null) return;
      if (event.target instanceof HTMLElement && event.target.closest("[role=dialog]")) return;
      event.preventDefault();
      dismissOverlay();
    };
    document.addEventListener("keydown", dismiss);
    return () => document.removeEventListener("keydown", dismiss);
  }, [showHint, showSlashMenu, dismissOverlay]);

  const edit = (text: string) => {
    editor?.edit(text);
    editor?.history.reset();
    setSlashIndex(0);
    setSlashDismissed(false);
  };
  const completeSlash = (command: SlashCommand) => {
    editor?.edit(`${command.name} `);
    setSlashIndex(0);
    setSlashDismissed(false);
    editor?.textarea.current?.focus();
  };
  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (!editor || isImeComposing(event.nativeEvent)) return;
    if (event.key === "Escape") return onOverlayKeyDown(event);
    if (showSlashMenu) {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        const step = event.key === "ArrowDown" ? 1 : -1;
        event.preventDefault();
        setSlashIndex((index) => (index + step + slashCommands.length) % slashCommands.length);
        return;
      }
      if (event.key === "Enter" || event.key === "Tab") {
        event.preventDefault();
        completeSlash(slashCommands[Math.min(slashIndex, slashCommands.length - 1)]);
        return;
      }
    }
    if ((event.key === "ArrowUp" || event.key === "ArrowDown") && !event.shiftKey && !event.metaKey && !event.ctrlKey && !event.altKey) {
      const { selectionStart, selectionEnd, value } = event.currentTarget;
      const direction = event.key === "ArrowUp" ? "up" : "down";
      if (selectionStart === selectionEnd && caretWantsHistory(value, selectionStart, direction) && editor.history.recall(direction, value)) {
        event.preventDefault();
        return;
      }
    }
    // Touch keyboards use Enter for a new line and the visible send button.
    if (event.key === "Enter" && !event.shiftKey && !isTouchDevice()) {
      event.preventDefault();
      editor.send();
    }
  };
  const trimmed = input.trim();
  const local = composerCommand(trimmed);
  const localLabel = local && {
    "/model": "Open model settings", "/rewind": "Open rewind dialog", "/showme": "Open viewer",
    "/reset": "Reset session", "/archive": "Archive session", "/fork": "Fork session",
    "/schedule": "Manage schedules",
  }[local];
  // Legacy snapshots identify active compaction but not general steering eligibility.
  const action = dispatch?.input_action ??
    (dispatch?.active_operation === "compact" ? "compact" : running ? undefined : "send");
  const maintenance = wikiMaintenanceIntent(input);
  const compact = /^\/compact(?:\s|$)/.test(trimmed);
  const draftHint = compact ? (trimmed === "/compact" ? "Queue compaction." : "Usage: /compact (no arguments).")
    : editor?.hasAttachments || editor?.uploadPending ? "Queue attachments for a separate turn."
    : maintenance ? inputHints.wiki : undefined;
  const canSteer = action === "steer" && !draftHint;
  const queue = !canSteer && action !== "send" && action !== "paused";
  const dispatchHint = queue && dispatch?.input_reason ? reasonHints[dispatch.input_reason]
    : action ? inputHints[action] : "Queue message";
  const hint = maintenance === "rewrite" ? wikiRewriteHint
    : localLabel ?? ((action === "steer" || !action) && draftHint ? draftHint : dispatchHint);
  const SendIcon = localLabel ? IconArrowUp : canSteer ? IconCornerUpRight : queue ? IconClock : IconArrowUp;
  const priority = action === "paused" || (!dispatch?.input_action && !dispatch?.items.some(item => item.priority));
  const placeholder = canSteer ? "Send to the running turn…" : queue ? (target
    ? "Send to queue, or press Esc to interrupt…" : "Send to queue…") : "Send a message…";
  return (
    <div className="chat-input-bar mt-auto shrink-0 bg-background px-6 pb-5 pt-2">
      {target?.kind === "claude_host" && <p className="mb-2 text-sm">
        Stop (Esc) ends remaining Claude work on this host, pauses the queue, cancels pending compaction
        and ends batch continuation and related questions. Saved results, background jobs and delegations stay intact.
      </p>}
      {dispatch?.stop_status === "stopping" && <p role="status">Stopping remaining Claude work…</p>}
      {dispatch?.stop_status === "unconfirmed" && <p role="alert">Claude host exit is unconfirmed. Work may still be running.</p>}
      {dispatchPaused && <p className="dispatch-pause-hint mb-2 text-xs text-muted-foreground">
        {priority && !local && "Your next message takes priority. "}Pending results stay paused until you resume processing.
      </p>}
      <div className="relative">
        {(showHint || showSlashMenu) && <div
          onKeyDown={onOverlayKeyDown}
          className="pointer-events-none absolute inset-x-0 bottom-full z-30 mb-2 flex flex-col gap-2"
          // Reserve the editor height (100%), bottom padding and safe areas.
          style={{ maxHeight: "calc(var(--app-h, 100dvh) - 100% - max(var(--bottom-bar-pad), env(safe-area-inset-bottom)) - env(safe-area-inset-top) - 1rem)" }}>
          {showHint && <div id={hintId} role="tooltip"
            className="pointer-events-auto max-w-full shrink-0 self-end rounded-lg border bg-card px-3 py-2 text-sm shadow-md">
            {hint}
          </div>}
          {showSlashMenu && <SlashCommandMenu commands={slashCommands} activeIndex={slashIndex}
            onSelect={completeSlash} onHoverIndex={setSlashIndex}
            className="pointer-events-auto overflow-y-auto" />}
        </div>}
        <div className="zero-composer overflow-hidden rounded-[14px] border border-gray-400 bg-card transition-colors focus-within:border-primary focus-within:ring-[3px] focus-within:ring-primary/10">
          {children}
          {editor?.history.waiting && <p role="status" className="px-3 text-xs text-muted-foreground">Loading full history message…</p>}
          {editor?.history.error && <p role="alert" className="px-3 text-xs text-destructive">{editor.history.error}</p>}
          <textarea ref={editor?.textarea} value={input} readOnly={!editor} onChange={(event) => edit(event.target.value)}
            onKeyDown={handleKeyDown} onPaste={editor?.paste}
            placeholder={placeholder}
            rows={1} enterKeyHint={isTouchDevice() ? "enter" : "send"}
            className="w-full resize-none field-sizing-content bg-transparent px-3 pt-2 pb-0 text-sm text-foreground placeholder:text-muted-foreground/50 border-0 outline-none focus:outline-none focus:ring-0 max-h-48" />
          <div className="composer-actions flex items-center justify-between gap-2 px-1.5 pb-1.5">
            <div className="flex items-center gap-1 text-muted-foreground">
              <button type="button"
                className="btn btn-attach inline-flex items-center justify-center size-8 rounded-lg transition-colors duration-200 hover:bg-accent hover:text-foreground disabled:opacity-40 disabled:cursor-not-allowed"
                aria-label="Attach file" title="Attach file" disabled={!editor?.canAttach} onClick={editor?.attach}>
                <IconPaperclip size={16} stroke={1.5} />
              </button>
              {contextMeter}
            </div>
            <div className="flex items-center gap-1">
              {target && <Button key={JSON.stringify([sessionId, dispatch.generation, target.revision])} type="button" variant="destructive" size="sm"
                className="btn btn-stop rounded-lg h-8 w-8 p-0 shrink-0" onClick={stop} aria-label="Stop" title="Stop (Esc)">
                <IconPlayerStop size={14} />
              </Button>}
              <div className="flex items-center gap-1"
                onPointerEnter={event => { if (event.pointerType === "mouse") setShowHint(true); }}
                onPointerLeave={event => { if (!event.currentTarget.contains(document.activeElement)) setShowHint(false); }}
                onFocus={() => setShowHint(true)} onBlur={() => setShowHint(false)}>
                <Button type="button" variant="ghost" size="icon" className="size-8 text-muted-foreground"
                  aria-label="Send action details" aria-describedby={showHint ? hintId : undefined}
                  onClick={event => { event.currentTarget.focus(); setShowHint(true); }}>
                  <IconInfoCircle />
                </Button>
                <Button type="button" size="sm" className="btn btn-send size-9 shrink-0 rounded-full p-0"
                  onClick={() => { setShowHint(false); editor?.send(); }}
                  disabled={!editor || editor.history.waiting || editor.recoveryBlocked
                    || (editor.uploadPending && !compact)
                    || (!trimmed && !editor.hasAttachments)}
                  aria-label={localLabel ?? (canSteer ? "Send to running turn" : queue ? "Queue message" : "Send message")}
                  aria-describedby={showHint ? hintId : undefined} title={hint}>
                  <SendIcon size={16} />
                </Button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
