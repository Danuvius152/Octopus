import { createContext, useContext, useState } from "react";
import type { TranscriptDetails } from "./transcriptDetails";

// Only the current chat owns these keys. Readers outside a transcript keep
// their own local state. A virtual unmount never amounts to a user toggle.
export const TranscriptExpansion = createContext<{
  active: boolean;
  reuse: TranscriptDetails;
  details: ReadonlySet<string>;
  toggle: (key: string, open: boolean) => void;
} | null>(null);

export type StepReader = { reuse: TranscriptDetails; open: boolean };

export function useTranscriptExpansion(key: string | undefined, owner?: object) {
  const view = useContext(TranscriptExpansion);
  const [local, setLocal] = useState<{ owner?: object; key?: string; open: boolean }>();
  const open = view && key ? view.details.has(key) : local?.owner === owner && local?.key === key && !!local?.open;
  return [open, (next: boolean) => {
    if (view && key) view.toggle(key, next);
    else setLocal({ owner, key, open: next });
  }] as const;
}
