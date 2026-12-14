import type { ModelSettings } from "../api";
import { Button } from "./ui/button";
import { Label } from "./ui/label";

export function ModelLookupStatus({ source, hasNames, cancel }: {
  source?: string;
  hasNames: boolean;
  cancel: () => void;
}) {
  return <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
    <p role="status">{source
      ? `${source} · ${hasNames ? "Verifying model and reasoning effort…" : "Connecting to Antigravity…"}`
      : "Loading model catalog…"}</p>
    {source && <Button type="button" size="sm" variant="outline" onClick={cancel}>Cancel check</Button>}
  </div>;
}

export function ModelSelect({
  id, value, onChange, catalog, inherited, disabled, allowClear,
}: {
  id: string;
  value: string;
  onChange: (value: string) => void;
  catalog: ModelSettings | null;
  inherited: string;
  disabled?: boolean;
  allowClear?: boolean;
}) {
  const models = catalog?.models ?? [];
  const candidates = catalog?.models_verified === false;
  const outsideCatalog = value && !models.some((model) => model.id === value);
  return (
    <div className="space-y-2">
      <Label htmlFor={id}>Model</Label>
      <select
        id={id}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        disabled={disabled || (!catalog && !(allowClear && value))}
        className="h-9 w-full rounded-lg border border-border bg-card px-3 text-sm"
      >
        <option value="">{inherited}</option>
        {models.map((model) => <option key={model.id} value={model.id} disabled={candidates}>
          {model.name}{candidates && " · verification pending"}
        </option>)}
        {outsideCatalog && <option value={value}>
          {value}{candidates ? " · verification pending" : catalog && " · outside catalog"}
        </option>}
      </select>
    </div>
  );
}
