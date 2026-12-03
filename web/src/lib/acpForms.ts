export type AcpFormValue = string | boolean | number | string[];

export type AcpFormAnswer = { version: 1; kind: "acp_form" } & (
  { action: "accept"; content: Record<string, AcpFormValue> } | { action: "decline" | "cancel" }
);

export type AcpFormDraft = Record<string, string | boolean | string[] | null>;

type TitledChoice = { const: string; title: string };
type ChoiceSchema = { enum?: string[]; oneOf?: TitledChoice[]; anyOf?: TitledChoice[] };
export type FormField = { title?: string; description?: string; default?: AcpFormValue } & (
  | ({ type: "string"; format?: string; minLength?: number; maxLength?: number } & ChoiceSchema)
  | { type: "number" | "integer"; minimum?: number; maximum?: number }
  | { type: "boolean" }
  | { type: "array"; items: ChoiceSchema; minItems?: number; maxItems?: number }
);

export interface AcpFormInfo {
  version: 1;
  message: string;
  requested_schema: { type: "object"; title?: string; description?: string;
    properties: Record<string, FormField>; required?: string[] };
  source: { scope: "root" | "child" | "request"; label: string };
}

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isStrings(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === "string");
}

function isChoices(value: unknown): value is TitledChoice[] {
  return Array.isArray(value) && value.every((choice) => isObject(choice)
    && typeof choice.const === "string" && typeof choice.title === "string");
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function isField(value: unknown): value is FormField {
  if (!isObject(value) || (value.title !== undefined && typeof value.title !== "string")
    || (value.description !== undefined && typeof value.description !== "string")) return false;
  switch (value.type) {
    case "boolean":
      return value.default === undefined || typeof value.default === "boolean";
    case "integer":
    case "number":
      return [value.minimum, value.maximum, value.default].every((item) => item === undefined || isFiniteNumber(item));
    case "string":
      return (value.enum === undefined || isStrings(value.enum)) && (value.oneOf === undefined || isChoices(value.oneOf))
        && [value.format, value.default].every((item) => item === undefined || typeof item === "string")
        && [value.minLength, value.maxLength].every((item) => item === undefined || isFiniteNumber(item));
    case "array":
      return isObject(value.items) && (isStrings(value.items.enum) || isChoices(value.items.anyOf))
        && [value.minItems, value.maxItems].every((item) => item === undefined || isFiniteNumber(item))
        && (value.default === undefined || isStrings(value.default));
    default:
      return false;
  }
}

export function isAcpForm(value: unknown): value is AcpFormInfo {
  if (!isObject(value) || value.version !== 1 || typeof value.message !== "string" || !isObject(value.source)
    || typeof value.source.label !== "string" || !["root", "child", "request"].includes(String(value.source.scope))) return false;
  const schema = value.requested_schema;
  return isObject(schema) && schema.type === "object" && isObject(schema.properties)
    && [schema.title, schema.description].every((text) => text === undefined || typeof text === "string")
    && Object.values(schema.properties).every(isField) && (schema.required === undefined || isStrings(schema.required));
}

export function formChoices(schema: ChoiceSchema): TitledChoice[] | undefined {
  return schema.oneOf ?? schema.anyOf ?? schema.enum?.map((value) => ({ const: value, title: value }));
}

export function initialFormField(field: FormField): AcpFormDraft[string] {
  if (typeof field.default === "number") return String(field.default);
  if (field.default !== undefined) return field.default;
  if (field.type === "array") return [];
  if (field.type === "string" && !formChoices(field)) return "";
  return null;
}

export function initialFormDraft(form: AcpFormInfo): AcpFormDraft {
  return Object.fromEntries(Object.entries(form.requested_schema.properties)
    .filter(([key, field]) => form.requested_schema.required?.includes(key) || field.default !== undefined)
    .map(([key, field]) => [key, initialFormField(field)]));
}

const decimal = /^([+-]?)(?:(\d+)(?:\.(\d*))?|\.(\d+))(?:e([+-]?\d+))?$/i;

function decimalIdentity(text: string): string | undefined {
  const parts = decimal.exec(text);
  if (!parts) return undefined;
  const [, sign, whole = "", fraction, fractionOnly, exponent = "0"] = parts;
  const fractional = fraction ?? fractionOnly ?? "";
  const digits = (whole + fractional).replace(/^0+/, "");
  const tail = /[1-9]0*$/.exec(digits);
  if (!tail) return "0";
  // Compare significand and scale without rounding the entered digits.
  const significant = digits.slice(0, tail.index + 1);
  const scale = Number(exponent) + digits.length - significant.length - fractional.length;
  return `${sign === "-" ? "-" : ""}${significant}e${scale}`;
}

export function formContent(form: AcpFormInfo, draft: AcpFormDraft): Record<string, AcpFormValue> | null {
  const fields = form.requested_schema.properties;
  const values: [string, AcpFormValue][] = [];
  for (const [key, field] of Object.entries(fields)) {
    if (!Object.hasOwn(draft, key) && !form.requested_schema.required?.includes(key)) continue;
    const value = Object.hasOwn(draft, key) ? draft[key] : initialFormField(field);
    if (value === null) return null;
    if (field.type === "number" || field.type === "integer") {
      if (typeof value !== "string") return null;
      const original = decimalIdentity(value);
      const number = Number(value);
      if (original === undefined || !Number.isFinite(number) || decimalIdentity(String(number)) !== original
        || (field.type === "integer" || Number.isInteger(number)) && !Number.isSafeInteger(number)
        || number < (field.minimum ?? -Infinity) || number > (field.maximum ?? Infinity)) return null;
      values.push([key, number]);
      continue;
    }
    if (field.type === "array") {
      if (!Array.isArray(value) || value.length < (field.minItems ?? 0) || value.length > (field.maxItems ?? Infinity)) return null;
    } else if (field.type === "string") {
      if (typeof value !== "string" || Array.from(value).length < (field.minLength ?? 0)
        || Array.from(value).length > (field.maxLength ?? Infinity)) return null;
    }
    values.push([key, value]);
  }
  return Object.fromEntries(values);
}

const formReplyReasons: Record<string, string> = {
  unsupported_schema: "The form could not be presented without losing information.",
  sensitive_input: "The form requested credentials or other sensitive information.",
  unsupported_scope: "The form could not be matched to the original work.",
  native_resolved: "The original request or tool ended.",
  native_cancelled: "Antigravity cancelled the original request.",
  attempt_ended: "The execution ended before an answer could be sent.",
  parent_stopped: "The execution was stopped.",
  expired: "The answer deadline passed.",
  needs_input: "This unattended work needs a user decision.",
};

export function acpFormReplyNotices(value: unknown) {
  if (!isObject(value) || value.version !== 1) return [];
  const { current = [], prior = [] } = value;
  if (!Array.isArray(current) || !Array.isArray(prior)) return [];
  const replies: unknown[] = [...current, ...prior.flatMap((attempt: unknown) =>
    isObject(attempt) && Array.isArray(attempt.replies) ? attempt.replies : [])];
  return replies.flatMap((reply) => {
    if (!isObject(reply) || reply.method !== "elicitation/create" || typeof reply.rpc_key !== "string"
      || typeof reply.connection_generation !== "string" || (reply.question_id == null && reply.reason == null)) return [];
    const action = reply.protocol_action === "accept" ? "Accept" : reply.protocol_action === "decline" ? "Decline" :
      reply.protocol_action === "cancel" ? "Cancel" : reply.protocol_action === "error" ? "A protocol error" : undefined;
    const delivery = reply.delivery === "not_written" ? "No reply was written to Antigravity." :
      action && reply.delivery === "may_have_written" ? `Writing ${action} began. Delivery is unconfirmed.` :
      action && reply.delivery === "drained" ? `${action} was written to Antigravity.` : undefined;
    if (!delivery) return [];
    return [{
      key: `${reply.connection_generation}:${reply.rpc_key}`,
      questionId: typeof reply.question_id === "string" ? reply.question_id : undefined,
      reason: typeof reply.reason === "string" && Object.hasOwn(formReplyReasons, reply.reason) ? formReplyReasons[reply.reason] : undefined,
      delivery,
      savedChoice: reply.local_choice === "accept" && reply.protocol_action !== "accept" ? "Your Accept choice was saved." :
        reply.local_choice === "decline" && reply.protocol_action !== "decline" ? "Your Decline choice was saved." : undefined,
    }];
  });
}
