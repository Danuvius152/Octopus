import { useEffect, useState } from "react";
import { readSubmission, type SubmissionReply } from "../lib/submission";
import { useSessionStore } from "../stores/sessionStore";

type Execution = Pick<NonNullable<SubmissionReply["execution"]>, "state" | "delivery_state">;

function ReturnLabel({ state, delivery_state: delivery, unavailable }: Partial<Execution> & { unavailable?: boolean }) {
  let label = "Return admitted";
  if (delivery === "unknown") label = "Native delivery unconfirmed";
  else if (state === "withdrawn") label = "Return withdrawn";
  else if (state === "done") label = delivery === "confirmed" ? "Native input accepted · parent turn settled" : "Parent turn settled";
  else if (delivery === "confirmed") {
    label = state === "unknown" ? "Native input accepted · parent turn unconfirmed"
      : "Native input accepted · awaiting parent turn";
  } else if (state === "unknown") label = "Return execution unconfirmed";
  else if (state === "pending") label = "Return queued";
  return <div className="text-right text-xs text-muted-foreground" role="status">
    {label}{unavailable ? " · status unavailable" : ""}
  </div>;
}

export function CopiedManagedReturnStatus({ evidence }: { evidence: object }) {
  const state = "state" in evidence && evidence.state === "done" ? "done"
    : "state" in evidence && evidence.state === "withdrawn" ? "withdrawn" : "unknown";
  const delivery = "delivery_state" in evidence &&
    (evidence.delivery_state === "confirmed" || evidence.delivery_state === "unknown") ? evidence.delivery_state : "none";
  return <ReturnLabel state={state} delivery_state={delivery} />;
}

export function ManagedReturnStatus({ sessionId, clientId, requestId }: {
  sessionId: string; clientId: string; requestId: string;
}) {
  const token = useSessionStore((state) => state.token);
  const connected = useSessionStore((state) => state.connected);
  const revision = useSessionStore((state) => state.dispatchStates[sessionId]?.revision);
  const generation = useSessionStore((state) => state.dispatchGeneration);
  const [execution, setExecution] = useState<SubmissionReply["execution"]>();
  const [unavailable, setUnavailable] = useState(false);
  const settled = execution?.state === "done" || execution?.state === "withdrawn";

  useEffect(() => {
    if (!token || settled) return;
    const controller = new AbortController();
    const path = "/api/sessions/" + encodeURIComponent(sessionId) + "/submissions/" + encodeURIComponent(clientId);
    void readSubmission(window.location.origin + path, {
      headers: { Authorization: `Bearer ${token}` }, method: "GET", signal: controller.signal,
    }, { sessionId, clientId, operation: "message" }).then((receipt) => {
      if (controller.signal.aborted) return;
      if (receipt.accepted && receipt.requestId === requestId && receipt.execution) {
        setExecution(receipt.execution);
        setUnavailable(false);
      } else {
        setUnavailable(true);
      }
    }).catch(() => {
      if (!controller.signal.aborted) setUnavailable(true);
    });
    return () => controller.abort();
  }, [clientId, connected, generation, requestId, revision, sessionId, settled, token]);

  return <ReturnLabel state={execution?.state} delivery_state={execution?.delivery_state} unavailable={unavailable} />;
}
