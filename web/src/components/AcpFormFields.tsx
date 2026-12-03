import { formChoices, initialFormField, type AcpFormDraft, type AcpFormInfo, type FormField } from "../lib/acpForms";
import { Input } from "./ui/input";

function AcpFieldInput({ label, field, value, onChange }: {
  label: string;
  field: FormField;
  value: AcpFormDraft[string];
  onChange: (value: AcpFormDraft[string]) => void;
}) {
  if (field.type === "boolean") {
    return <select aria-label={label} className="rounded border border-input bg-background px-2 py-1"
      value={typeof value === "boolean" ? String(value) : ""} onChange={(event) => {
        onChange(event.target.value === "" ? null : event.target.value === "true");
      }}>
      <option value="">Choose…</option><option value="true">Yes</option><option value="false">No</option>
    </select>;
  }
  if (field.type === "array") {
    const selected = Array.isArray(value) ? value : [];
    return <div className="space-y-1">{formChoices(field.items)?.map((option) =>
      <label key={option.const} className="flex items-center gap-2">
        <input type="checkbox" checked={selected.includes(option.const)}
          onChange={(event) => onChange(event.target.checked ? [...selected, option.const] :
            selected.filter((item) => item !== option.const))} />
        {option.title || option.const || "(empty string)"}
      </label>)}</div>;
  }
  const options = field.type === "string" ? formChoices(field) : undefined;
  if (options) {
    const index = options.findIndex((option) => option.const === value);
    const labels = options.map((option) => option.title || option.const || "(empty string)");
    const placeholder = labels.includes("Choose…") ? "" : "Choose…";
    return <select aria-label={label} className="rounded border border-input bg-background px-2 py-1"
      value={index >= 0 ? String(index) : ""} onChange={(event) => {
        onChange(event.target.value === "" ? null : options[Number(event.target.value)].const);
      }}>
      <option value="">{placeholder}</option>
      {options.map((option, index) =>
        <option key={option.const} value={index}>{labels[index]}</option>)}
    </select>;
  }
  if (field.type === "string") {
    return <textarea aria-label={label} rows={2} className="w-full rounded border border-input bg-background px-2 py-1"
      value={typeof value === "string" ? value : ""}
      onChange={(event) => onChange(event.target.value)} />;
  }
  return <Input aria-label={label} type="text" inputMode={field.type === "integer" ? "numeric" : field.type === "number" ? "decimal" : undefined}
    value={typeof value === "string" ? value : ""} onChange={(event) => onChange(event.target.value)} />;
}

export function AcpFormFields({ form, draft, setDraft, disabled }: {
  form: AcpFormInfo;
  draft: AcpFormDraft;
  setDraft: (draft: AcpFormDraft) => void;
  disabled: boolean;
}) {
  const { title, description, properties, required: requiredFields } = form.requested_schema;
  return <>
    <div className="space-y-2">
      {title && <h3 className="whitespace-pre-wrap break-words text-sm font-semibold">{title}</h3>}
      <p className="whitespace-pre-wrap break-words text-sm">{form.message}</p>
      {description && <p className="whitespace-pre-wrap break-words text-sm text-muted-foreground">{description}</p>}
    </div>
    {Object.entries(properties).map(([name, field]) => {
      const required = requiredFields?.includes(name);
      const included = Object.hasOwn(draft, name);
      const label = field.title || name;
      return <fieldset key={name} disabled={disabled} className="space-y-2">
        <legend className="text-sm font-semibold">{label}</legend>
        {field.description && <p className="whitespace-pre-wrap text-xs text-muted-foreground">{field.description}</p>}
        {!required && <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" checked={included} onChange={(event) => {
            if (event.target.checked) setDraft({ ...draft, [name]: initialFormField(field) });
            else {
              const next = { ...draft };
              delete next[name];
              setDraft(next);
            }
          }} />
          Include {label}
        </label>}
        {(required || included) && <AcpFieldInput label={label} field={field}
          value={included ? draft[name] : initialFormField(field)} onChange={(value) => setDraft({ ...draft, [name]: value })} />}
      </fieldset>;
    })}
  </>;
}
