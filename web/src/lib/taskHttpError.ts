/** Task endpoints return a string detail when available, even on conflicts. */
export class TaskHttpError extends Error {}

export async function taskHttpError(response: Response, label: string) {
  let message = `${label} (HTTP ${response.status}).`;
  try {
    const value: unknown = await response.json();
    if (value && typeof value === "object" && "detail" in value && typeof value.detail === "string") {
      message += ` ${value.detail}`;
    }
  } catch { /* The HTTP status remains useful without a readable body. */ }
  return new TaskHttpError(message);
}
