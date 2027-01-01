/** Human maintenance intent; lookup is always available. */
export type WikiMessageMode = "auto" | "read" | "maintain";

export const wikiRewriteHint = "Put the Wiki maintenance command and its target together on the first line.";

// Match Python str.split and str.splitlines at the trusted input boundary.
// eslint-disable-next-line no-control-regex
const whitespace = /[\p{White_Space}\u001c-\u001f]+/u;
// eslint-disable-next-line no-control-regex
const lineBreak = /[\n\r\v\f\u001c-\u001e\u0085\u2028\u2029]/u;

function commandText(text: string) {
  let start = 0, end = text.length;
  const edge = (char: string) => whitespace.test(char) || char === "\ufeff";
  while (start < end && edge(text[start])) start++;
  while (end > start && edge(text[end - 1])) end--;
  return text.slice(start, end);
}

export function wikiMaintenanceIntent(text: string): "maintain" | "rewrite" | "verifyPath" | null {
  const trimmed = commandText(text);
  const words = trimmed.split(whitespace, 4).filter(Boolean);
  const [command, verb] = words;
  if (command !== "/wiki维护" && !(command === "/wiki" && (verb === "维护" || verb === "maintain"))) return null;
  const prefix = command === "/wiki维护" ? 1 : 2;
  const line = commandText(trimmed.split(lineBreak, 1)[0]);
  const first = line.split(whitespace, 4).filter(Boolean);
  if (first.length < Math.min(words.length, prefix + 1)) return "rewrite";
  if (first[prefix] && lineBreak.test(trimmed)) {
    // Only the start of a target opens a quoted path. Preserve literal apostrophes.
    let quote = "";
    let escaped = false, boundary = true;
    for (const char of line) {
      if (escaped) escaped = false;
      else if (char === "\\" && quote !== "'") escaped = true;
      else if (quote === char) quote = "";
      else if (!quote && boundary && (char === "'" || char === '"')) quote = char;
      else if (!quote && whitespace.test(char)) {
        boundary = true;
        continue;
      }
      boundary = false;
    }
    // Only the account's current index can distinguish a literal quote
    // from a second target continued on the next line.
    if (quote && !/^['"]/.test(first[prefix]) && /\.(md|markdown)$/i.test(line)) return "verifyPath";
    if (escaped || quote) return "rewrite";
  }
  return "maintain";
}
