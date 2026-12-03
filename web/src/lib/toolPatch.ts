import type { components } from "../api/contracts";

type SavedToolPatch = components["schemas"]["ToolPatchMessage"]["content"];
export type ToolPatch = Partial<Omit<SavedToolPatch, "mode">> & { mode: SavedToolPatch["mode"] };
export const toolPatchFields = ["name", "raw_input", "raw_output", "content"] as const;
export type ToolPatchField = typeof toolPatchFields[number];

export function isPatchField(value: unknown): value is ToolPatchField {
  return toolPatchFields.some((key) => key === value);
}

function object(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function jsonValue(value: unknown): boolean {
  const pending = [value];
  const seen = new Set<object>();
  while (pending.length) {
    const item = pending.pop();
    if (item === null || typeof item === "string" || typeof item === "boolean" ||
        typeof item === "number" && Number.isFinite(item)) continue;
    if (!Array.isArray(item) && !object(item) || seen.has(item)) return false;
    seen.add(item);
    for (const child of Object.values(item)) pending.push(child);
  }
  return true;
}

/** Browser previews retain mode and may omit every display field. */
export function isToolPatchShape(value: unknown): value is ToolPatch {
  if (!object(value) || Object.keys(value).some((key) => key !== "mode" && !isPatchField(key))) return false;
  if (value.mode !== "snapshot" && value.mode !== "update" ||
      value.name != null && (typeof value.name !== "string" || !value.name.length)) return false;
  return (!Object.hasOwn(value, "content") || Array.isArray(value.content)) &&
    toolPatchFields.slice(1).every((key) => !Object.hasOwn(value, key) || jsonValue(value[key]));
}
