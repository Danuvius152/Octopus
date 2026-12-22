import { type ClassValue, clsx } from "clsx";
import { twMerge } from "tailwind-merge";

/** Combine Tailwind class names, merging conflicting utilities sensibly.
 *
 * Pattern lifted from shadcn / vm0 (`packages/ui/src/lib/utils.ts`).
 * `clsx` collapses falsy values + arrays; `twMerge` resolves conflicts
 * so `cn("px-2", "px-4")` returns `"px-4"` not `"px-2 px-4"`.
 */
export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

export function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

export function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}
