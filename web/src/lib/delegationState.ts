import type { components } from "../api/contracts";

type DelegationState = components["schemas"]["DelegationResponse"]["state"];
type Phase = NonNullable<components["schemas"]["DelegationResponse"]["phase"]>;
export const phaseLabel: Record<Phase, string> = {
  queued: "Queued",
  queued_quota: "Waiting for an execution slot",
  queued_paused: "Queue paused",
  queued_busy: "Waiting for earlier work",
  starting: "Starting",
  executing: "Executing",
  waiting_answer: "Waiting for an answer",
  waiting_children: "Waiting for delegated replies",
  finishing: "Finishing",
  return_pending: "Return pending",
  unconfirmed: "Phase unconfirmed",
};
export const isDelegationPhase = (value: unknown): value is Phase =>
  typeof value === "string" && Object.hasOwn(phaseLabel, value);

export const roundKey = (work: { delegation_id: string; work_id?: string | null }) =>
  JSON.stringify([work.delegation_id, work.work_id]);

const states: Record<DelegationState, true> = {
  running: true, completed: true, failed: true, cancelled: true, interrupted: true,
};

export const isDelegationState = (value: unknown): value is DelegationState =>
  typeof value === "string" && Object.hasOwn(states, value);
