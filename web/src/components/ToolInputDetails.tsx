import { presentToolInput, type ToolInputSource } from "../lib/messagePresentation";

/** Present tool arguments without mixing in the runtime's saved audit envelopes. */
export function ToolInputDetails({ message }: { message: ToolInputSource & { tool_preview_omitted?: readonly string[] | null } }) {
  const hasEffectiveUpdate = Object.hasOwn(message, "tool_raw_input");
  const notice = !hasEffectiveUpdate && message.tool_preview_omitted?.includes("tool_input");
  const text = message.tool_input || hasEffectiveUpdate ? presentToolInput(message) : undefined;

  return <>
    {text !== undefined && <pre className="tool-detail max-h-80 overflow-auto whitespace-pre-wrap break-words border-t border-gray-300 bg-card px-4 py-2.5 font-mono text-[11.5px] text-gray-900">
      {text}
    </pre>}
    {notice && <p className="px-4 py-2 text-xs text-muted-foreground">Some arguments are only available in the full saved message.</p>}
  </>;
}
