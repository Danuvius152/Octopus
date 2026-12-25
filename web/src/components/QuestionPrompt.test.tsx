import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { QuestionPrompt } from "./QuestionPrompt";
import { useSessionStore, type PendingQuestion } from "../stores/sessionStore";
import { confirmQuestionReceipt } from "../lib/questionDrafts";
import type { SubmissionReply } from "../lib/submission";
import { deferred } from "../test-support/deferred";

const form: PendingQuestion = { question_id: "optional", request_id: "request", attempt_id: "attempt",
  questions: [{ question: "Your decision?" }], interaction_policy: "human", wait_mode: "optional", snoozed: false,
  deadline: "2026-11-04T08:02:00Z" };

beforeEach(() => {
  useSessionStore.setState(useSessionStore.getInitialState(), true);
  useSessionStore.setState({ pendingQuestions: { session: [form] } });
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); });

it("loads the original large question before enabling answers and keeps current snooze facts", async () => {
  useSessionStore.setState({ token: "question-token" });
  let finish!: (value: Response) => void;
  const fetcher = vi.fn(() => new Promise<Response>((resolve) => { finish = resolve; }));
  vi.stubGlobal("fetch", fetcher);
  const onSubmit = vi.fn();
  const preview = { ...form, questions: [], message_seq: 3, body_state: "preview" as const,
    detail_ref: "/api/sessions/session/messages/3" };
  useSessionStore.setState({ pendingQuestions: { session: [preview] } });
  const view = render(<QuestionPrompt sessionId="session" question={preview} onSubmit={onSubmit} />);
  expect(screen.getByRole("button", { name: "Submit" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Submit" }));
  expect(onSubmit).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Load full question" }));
  view.rerender(<QuestionPrompt sessionId="session" question={{ ...preview, snoozed: true, deadline: null }} onSubmit={onSubmit} />);
  await act(async () => finish(Response.json({ role: "assistant", type: "question_request", seq: 3,
    tool_use_id: form.question_id, tool_input: { questions: [{ question: "Original full question?", options: [{ label: "Exact option" }] }],
      request_id: form.request_id, attempt_id: form.attempt_id, snoozed: false, deadline: form.deadline } })));
  await waitFor(() => expect(screen.getByText("Original full question?")).toBeVisible());
  expect(screen.getByText("Automatic expiry paused · waiting for your answer")).toBeVisible();
  fireEvent.click(screen.getByLabelText("Exact option"));
  fireEvent.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(form.question_id,
    [{ selected: ["Exact option"], text: undefined }], expect.objectContaining({ requestId: form.request_id, attemptId: form.attempt_id })));
});

it("derives grace and countdown from the owner deadline even after remount", () => {
  vi.useFakeTimers(); vi.setSystemTime(new Date("2026-11-04T08:00:00Z"));
  const props = { sessionId: "session", question: form, onSubmit: vi.fn() };
  const view = render(<QuestionPrompt {...props} />);
  expect(screen.getByText(/initial grace period/)).toBeVisible();
  act(() => vi.advanceTimersByTime(60_000));
  expect(screen.getByText("Automatic unanswered response in 60s")).toBeVisible();
  view.unmount();
  act(() => vi.advanceTimersByTime(30_000));
  render(<QuestionPrompt {...props} />);
  expect(screen.getByText("Automatic unanswered response in 30s")).toBeVisible();
  expect(props.onSubmit).not.toHaveBeenCalled();
});

it("keeps malformed full question options behind the preview and allows another read", async () => {
  useSessionStore.setState({ token: "question-token" });
  const preview = { ...form, questions: [], message_seq: 3, body_state: "preview" as const,
    detail_ref: "/api/sessions/session/messages/3" };
  const saved = { role: "assistant", type: "question_request", seq: 3, tool_use_id: form.question_id,
    tool_input: { request_id: form.request_id, attempt_id: form.attempt_id, questions: [{ question: "Original question", options: "broken" }] } };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json(saved))
    .mockResolvedValueOnce(Response.json({ ...saved, tool_input: { ...saved.tool_input,
      questions: [{ question: "Original question", options: [{ label: "Original option" }] }] } })));
  render(<QuestionPrompt sessionId="session" question={preview} onSubmit={vi.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: "Load full question" }));
  await waitFor(() => expect(screen.getByRole("alert")).toBeVisible());
  expect(screen.getByRole("button", { name: "Submit" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Load full question" }));
  await waitFor(() => expect(screen.getByLabelText("Original option")).toBeVisible());
});

it("requires active interaction to request one owner snooze and keeps the deadline until owner confirmation", async () => {
  const onSnooze = vi.fn(async () => ({ accepted: true }));
  render(<><button>Outside</button><QuestionPrompt sessionId="session" question={form} onSubmit={vi.fn()} onSnooze={onSnooze} /></>);
  const input = screen.getByRole("textbox");
  act(() => input.focus());
  expect(onSnooze).not.toHaveBeenCalled();
  act(() => screen.getByRole("button", { name: "Outside" }).focus());
  fireEvent.keyDown(document.activeElement!, { key: "Tab" });
  await act(async () => input.focus());
  fireEvent.keyUp(input, { key: "Tab" });
  fireEvent.pointerDown(input);
  fireEvent.change(input, { target: { value: "My decision" } });
  fireEvent.keyDown(input, { key: "ArrowLeft" });
  expect(onSnooze).toHaveBeenCalledTimes(1);
  expect(onSnooze).toHaveBeenCalledWith("optional", expect.objectContaining({
    clientCommandId: expect.any(String), requestId: "request", attemptId: "attempt",
  }));
  expect(screen.queryByText("Automatic expiry paused · waiting for your answer")).not.toBeInTheDocument();
});

it("clears an earlier snooze error as soon as an answer starts sending", async () => {
  const answer = deferred<SubmissionReply>();
  const onSubmit = vi.fn(() => answer.promise);
  const onSnooze = vi.fn(async () => ({ accepted: false }));
  render(<QuestionPrompt sessionId="session" question={form} onSubmit={onSubmit} onSnooze={onSnooze} />);
  const input = screen.getByRole("textbox");
  fireEvent.change(input, { target: { value: "Next week" } });
  expect(await screen.findByRole("alert")).toHaveTextContent("Pausing automatic expiry was not confirmed.");

  fireEvent.click(screen.getByRole("button", { name: "Submit" }));
  expect(screen.getByRole("button", { name: "Confirming…" })).toBeDisabled();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();

  await act(async () => answer.resolve({ accepted: false, message: "Choose a specific date." }));
  expect(screen.getByRole("alert")).toHaveTextContent("Choose a specific date.");
  expect(input).toHaveValue("Next week");
});

it("keeps the current answer rejection visible when an earlier snooze fails late", async () => {
  const snooze = deferred<SubmissionReply>();
  const onSnooze = vi.fn(() => snooze.promise);
  const onSubmit = vi.fn(async () => ({ accepted: false, message: "Choose a specific date." }));
  render(<QuestionPrompt sessionId="session" question={form} onSubmit={onSubmit} onSnooze={onSnooze} />);
  const input = screen.getByRole("textbox");
  fireEvent.change(input, { target: { value: "Next week" } });
  expect(onSnooze).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Choose a specific date.");

  await act(async () => snooze.resolve({ accepted: false }));
  expect(screen.getByRole("alert")).toHaveTextContent("Choose a specific date.");
  expect(input).toHaveValue("Next week");
  expect(screen.getByRole("button", { name: "Submit" })).toBeEnabled();
});

it("keeps a same-ID question's diagnosis separate when the attempt changes", async () => {
  const oldSnooze = deferred<SubmissionReply>();
  const onSnooze = vi.fn().mockReturnValueOnce(oldSnooze.promise).mockResolvedValueOnce({ accepted: true });
  const onSubmit = vi.fn(async () => ({ accepted: false, message: "Choose a date for the new attempt." }));
  const props = { sessionId: "session", onSubmit, onSnooze };
  const view = render(<QuestionPrompt {...props} question={form} />);
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Previous draft" } });

  const nextQuestion = { ...form, attempt_id: "new-attempt" };
  act(() => useSessionStore.getState().addPendingQuestion("session", nextQuestion));
  view.rerender(<QuestionPrompt {...props} question={nextQuestion} />);
  const input = screen.getByRole("textbox");
  expect(input).toHaveValue("");
  fireEvent.change(input, { target: { value: "Current draft" } });
  expect(onSnooze).toHaveBeenLastCalledWith(form.question_id, expect.objectContaining({ attemptId: "new-attempt" }));
  fireEvent.click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Choose a date for the new attempt.");

  await act(async () => oldSnooze.reject(new Error("Old snooze failed")));
  expect(screen.getByRole("alert")).toHaveTextContent("Choose a date for the new attempt.");
  expect(input).toHaveValue("Current draft");
});

it("keeps the rejection and draft when the same question remounts during snooze", async () => {
  const snooze = deferred<SubmissionReply>();
  const onSnooze = vi.fn(() => snooze.promise);
  const onSubmit = vi.fn(async () => ({ accepted: false, message: "Choose a specific date." }));
  const props = { sessionId: "session", question: form, onSubmit, onSnooze };
  const view = render(<QuestionPrompt {...props} />);
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Next week" } });
  fireEvent.click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Choose a specific date.");

  view.unmount();
  const restoredQuestion = { ...form };
  useSessionStore.getState().setPendingQuestions("session", [restoredQuestion]);
  render(<QuestionPrompt {...props} question={restoredQuestion} />);
  const input = screen.getByRole("textbox");
  expect(input).toHaveValue("Next week");
  fireEvent.change(input, { target: { value: "Next Monday" } });
  await act(async () => snooze.resolve({ accepted: false }));

  expect(onSnooze).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("alert")).toHaveTextContent("Choose a specific date.");
  expect(input).toHaveValue("Next Monday");
});

it("retains an ACP form draft across a remount and submits the original typed values", async () => {
  const typed: PendingQuestion = { ...form, question_id: "acp", questions: [], wait_mode: "blocking",
    form: { version: 1, message: "Choose values", source: { scope: "child", label: "Child worker" },
      requested_schema: { type: "object", required: ["allow", "count", "color", "flags", "note"], properties: {
        allow: { type: "boolean", title: "Allow" },
        count: { type: "integer", title: "Count" },
        color: { type: "string", title: "Color", oneOf: [{ const: "2", title: "Amber" }] },
        flags: { type: "array", title: "Flags", items: { anyOf: [{ const: "a", title: "Alpha" }, { const: "b", title: "Beta" }] } },
        note: { type: "string", title: "Note", default: "First line\nSecond line" },
        other: { type: "string", title: "Other" },
      } } },
  };
  useSessionStore.setState({ pendingQuestions: { session: [typed] } });
  const onSubmit = vi.fn(async () => ({ accepted: true }));
  const props = { sessionId: "session", question: typed, onSubmit };
  const view = render(<QuestionPrompt {...props} />);
  expect(screen.getByText("Child worker is asking")).toBeVisible();
  expect(screen.getByRole("button", { name: "Submit" })).toBeDisabled();
  fireEvent.change(screen.getByLabelText("Allow"), { target: { value: "false" } });
  fireEvent.change(screen.getByLabelText("Count"), { target: { value: "0" } });
  fireEvent.change(screen.getByLabelText("Color"), { target: { value: "0" } });
  fireEvent.click(screen.getByLabelText("Alpha"));
  fireEvent.click(screen.getByLabelText("Beta"));
  view.unmount();
  render(<QuestionPrompt {...props} />);
  expect(screen.getByLabelText("Allow")).toHaveValue("false");
  expect(screen.getByLabelText("Count")).toHaveValue("0");
  expect(screen.getByRole("textbox", { name: "Note" })).toHaveValue("First line\nSecond line");
  expect(screen.getByLabelText("Include Other")).not.toBeChecked();
  expect(screen.getByRole("button", { name: "Decline" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(onSubmit).toHaveBeenCalledWith("acp", {
    version: 1, kind: "acp_form", action: "accept",
    content: { allow: false, count: 0, color: "2", flags: ["a", "b"], note: "First line\nSecond line" },
  }, expect.objectContaining({ requestId: "request", attemptId: "attempt" })));
});

it("keeps an invalid Antigravity integer available for correction before submitting a safe integer", async () => {
  const typed: PendingQuestion = { ...form, question_id: "acp-integer", questions: [], wait_mode: "blocking",
    form: { version: 1, message: "Choose a count", source: { scope: "root", label: "Antigravity" },
      requested_schema: { type: "object", properties: { count: { type: "integer", title: "Count" } }, required: ["count"] } },
  };
  useSessionStore.setState({ pendingQuestions: { session: [typed] } });
  const onSubmit = vi.fn(async () => ({ accepted: true }));
  render(<QuestionPrompt sessionId="session" question={typed} onSubmit={onSubmit} />);
  const count = screen.getByLabelText("Count");
  const submit = screen.getByRole("button", { name: "Submit" });
  for (const invalid of ["9007199254740990.5", "90071992547409905e-1", "1e-400", "9007199254740992"]) {
    fireEvent.change(count, { target: { value: invalid } });
    expect(count).toHaveValue(invalid);
    expect(submit).toBeDisabled();
  }
  expect(onSubmit).not.toHaveBeenCalled();
  fireEvent.change(count, { target: { value: "9.007199254740991e15" } });
  fireEvent.click(submit);
  await waitFor(() => expect(onSubmit).toHaveBeenCalledWith("acp-integer", {
    version: 1, kind: "acp_form", action: "accept", content: { count: Number.MAX_SAFE_INTEGER },
  }, expect.anything()));
});

it("keeps a decimal above the original Antigravity bound editable without sending its rounded value", async () => {
  const typed: PendingQuestion = { ...form, question_id: "acp-decimal", questions: [], wait_mode: "blocking",
    form: { version: 1, message: "Choose a ratio", source: { scope: "root", label: "Antigravity" },
      requested_schema: { type: "object", properties: { ratio: { type: "number", title: "Ratio", maximum: 1 } }, required: ["ratio"] } },
  };
  useSessionStore.setState({ pendingQuestions: { session: [typed] } });
  const onSubmit = vi.fn(async () => ({ accepted: true }));
  render(<QuestionPrompt sessionId="session" question={typed} onSubmit={onSubmit} />);
  const ratio = screen.getByLabelText("Ratio");
  const submit = screen.getByRole("button", { name: "Submit" });
  fireEvent.change(ratio, { target: { value: "1.00000000000000001" } });
  expect(ratio).toHaveValue("1.00000000000000001");
  expect(submit).toBeDisabled();
  expect(onSubmit).not.toHaveBeenCalled();
  fireEvent.change(ratio, { target: { value: "+.100e0" } });
  fireEvent.click(submit);
  await waitFor(() => expect(onSubmit).toHaveBeenCalledWith("acp-decimal", {
    version: 1, kind: "acp_form", action: "accept", content: { ratio: 0.1 },
  }, expect.anything()));
});

it.each(["Decline", "Cancel"] as const)("recovers an ACP %s with the original saved command instead of submitting again", async (label) => {
  const typed: PendingQuestion = { ...form, question_id: "acp-dismissal", questions: [], wait_mode: "blocking",
    form: { version: 1, message: "Choose a value", source: { scope: "root", label: "Antigravity" },
      requested_schema: { type: "object", properties: { value: { type: "boolean" } }, required: ["value"] } },
  };
  const action = label === "Decline" ? "decline" : "cancel";
  const selected = { version: 1, kind: "acp_form", action };
  const onSubmit = vi.fn(async (_id, _answers, _target) => ({ accepted: false, state: "unknown" as const }));
  useSessionStore.setState({ token: "question-token", pendingQuestions: { session: [typed] } });
  render(<QuestionPrompt sessionId="session" question={typed} onSubmit={onSubmit} />);
  fireEvent.click(screen.getByRole("button", { name: label }));
  await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(typed.question_id, selected,
    expect.objectContaining({ clientCommandId: expect.any(String) })));
  const [key] = Object.keys(useSessionStore.getState().questionDrafts);
  const [{ transmission }] = Object.values(useSessionStore.getState().questionDrafts);
  expect(transmission?.state).toBe("unknown");
  const fetcher = vi.fn().mockResolvedValue(Response.json({ state: "resolved", resolution: {
    question_id: typed.question_id, request_id: typed.request_id, attempt_id: typed.attempt_id,
    disposition: "closed", client_command_id: transmission?.id, form_answer: selected,
  } }));
  vi.stubGlobal("fetch", fetcher);
  await act(async () => confirmQuestionReceipt(key));
  expect(fetcher).toHaveBeenCalledWith(`/api/sessions/session/questions/${typed.question_id}/result`, expect.any(Object));
  expect(onSubmit).toHaveBeenCalledTimes(1);
  expect(useSessionStore.getState().questionDrafts).toEqual({});
});

it.each([false, true])("disables standard radio, checkbox, and free-text inputs while submission is pending or unknown (multi=%s)", async (multi) => {
  const standard: PendingQuestion = {
    question_id: multi ? "std-multi" : "std-single",
    request_id: "request",
    attempt_id: "attempt",
    wait_mode: "blocking",
    questions: [{
      question: "Pick one or more",
      multiSelect: multi,
      options: [{ label: "Alpha" }, { label: "Beta" }],
    }],
  };
  useSessionStore.setState({ pendingQuestions: { session: [standard] } });
  const reply = deferred<SubmissionReply>();
  const onSubmit = vi.fn(() => reply.promise);
  render(<QuestionPrompt sessionId="session" question={standard} onSubmit={onSubmit} />);

  const alpha = screen.getByLabelText("Alpha");
  const beta = screen.getByLabelText("Beta");
  const text = screen.getByPlaceholderText("Or type your own answer…");
  expect(alpha).toBeEnabled();
  expect(beta).toBeEnabled();
  expect(text).toBeEnabled();

  fireEvent.click(alpha);
  fireEvent.click(screen.getByRole("button", { name: "Submit" }));
  expect(alpha).toBeDisabled();
  expect(beta).toBeDisabled();
  expect(text).toBeDisabled();

  await act(async () => {
    reply.resolve({ accepted: false, state: "unknown" });
    await reply.promise;
  });
  expect(alpha).toBeDisabled();
  expect(beta).toBeDisabled();
  expect(text).toBeDisabled();
});
