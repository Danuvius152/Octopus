import { useId, type ComponentProps } from "react";
import { IconFileText } from "@tabler/icons-react";
import type { ExtraProps } from "react-markdown";
import type { FilePosition } from "../api";
import { readFileReference } from "../lib/fileReference";
import { sessionFileTarget, type FileTarget } from "../lib/privateFile";
import { useFileTransfer } from "../hooks/useFileTransfer";
import { useSessionStore } from "../stores/sessionStore";

type AnchorProps = ComponentProps<"a"> & ExtraProps;

export function ChatLink({ node, sessionId, ...props }: AnchorProps & { sessionId: string }) {
  const reference = readFileReference(node);
  if (!reference) return <MarkdownAnchor {...props} />;
  return <FileReferenceButton opensDialog position={reference.position} title={props.title} onOpen={() => {
    const { path, position, unsupported } = reference;
    useSessionStore.getState().openViewer(sessionId, path, { position, mode: unsupported ? "unsupported" : undefined });
  }}>
    {props.children}
  </FileReferenceButton>;
}

export function MarkdownAnchor(props: ComponentProps<"a">) {
  // The Markdown sanitizer returns "" for blocked URLs. An empty href would reload the chat.
  if (!props.href?.trim()) return <a {...props} href={undefined} />;
  const target = sessionFileTarget(props.href);
  if (target) return <SessionFileButton target={target} title={props.title}>{props.children}</SessionFileButton>;
  if (externalWebLink(props.href)) return <a {...props} target="_blank" rel="noopener noreferrer" />;
  return <a {...props} />;
}

function externalWebLink(href: string) {
  try {
    const url = new URL(href, location.href);
    return (url.protocol === "http:" || url.protocol === "https:") && url.origin !== location.origin;
  } catch {
    return false;
  }
}

function SessionFileButton({ target, title, children }: { target: FileTarget } & Pick<AnchorProps, "title" | "children">) {
  const token = useSessionStore(state => state.token);
  const transfer = useFileTransfer(target, token, "download");
  const preview = new URL(target.url).searchParams.getAll("preview").at(-1);
  const wantsPreview = !target.attachment && /^(true|1|on|yes|y|t)$/i.test(preview ?? "");
  return <>
    <button type="button" className="underline" title={title}
      onClick={() => void transfer.run(wantsPreview ? "preview" : "download")}>{children}</button>
    {transfer.error && <span role="alert">{transfer.error}</span>}
  </>;
}

export function FileReferenceButton({ position, onOpen, opensDialog, title, children }: Pick<AnchorProps, "title" | "children"> & {
  position?: FilePosition;
  onOpen: () => void;
  opensDialog?: boolean;
}) {
  const id = useId();
  const location = position?.kind === "lines" ? position.end == null
    ? `line ${position.start}` : `lines ${position.start}–${position.end}`
    : position?.kind === "heading" ? `heading ${position.slug}` : undefined;
  return <button type="button" className="markdown-file-link" title={title} aria-haspopup={opensDialog ? "dialog" : undefined}
    aria-labelledby={`${id}-action ${id}-label${location ? ` ${id}-position` : ""}`}
    onClick={(event) => {
      event.currentTarget.focus({ preventScroll: true });
      onOpen();
    }}>
    <IconFileText size={14} aria-hidden="true" />
    <span id={`${id}-action`} hidden aria-label="Open file:" />
    <span id={`${id}-label`}>{children}</span>
    {location && <span id={`${id}-position`} aria-label={`at ${location}`} data-file-position={location} />}
  </button>;
}
