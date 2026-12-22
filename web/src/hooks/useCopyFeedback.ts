import { useCallback, useEffect, useRef, useState } from "react";

/** Tracks transient copy confirmation state with sequence guards and timer cleanup. */
export function useCopyFeedback(resetMs: number) {
  const [copied, setCopied] = useState(false);
  const seqRef = useRef(0);
  const timerRef = useRef<number | undefined>(undefined);

  const clearTimer = () => {
    if (timerRef.current !== undefined) {
      window.clearTimeout(timerRef.current);
      timerRef.current = undefined;
    }
  };

  const reset = useCallback(() => {
    seqRef.current++;
    clearTimer();
    setCopied(false);
  }, []);

  useEffect(() => () => {
    seqRef.current++;
    clearTimer();
  }, []);

  const copy = useCallback(async (text: string): Promise<boolean> => {
    const seq = ++seqRef.current;
    clearTimer();
    if (!navigator.clipboard?.writeText) {
      setCopied(false);
      return false;
    }
    try {
      await navigator.clipboard.writeText(text);
      if (seqRef.current !== seq) return false;
      setCopied(true);
      timerRef.current = window.setTimeout(() => {
        timerRef.current = undefined;
        if (seqRef.current === seq) setCopied(false);
      }, resetMs);
      return true;
    } catch {
      if (seqRef.current === seq) setCopied(false);
      return false;
    }
  }, [resetMs]);

  return { copied, copy, reset };
}
