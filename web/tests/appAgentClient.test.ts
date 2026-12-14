import { readFile } from "node:fs/promises";
import { resolve } from "node:path";
import { expect, it, vi } from "vitest";
import { deferred } from "../src/test-support/deferred";

const baseUrl = "http://localhost/apps/example/agent/";
const receipt = { code: "response_wait_timeout", conversation_id: "conversation", request_id: "original-request",
  operation_terminal: false, state: "running", status_url: "/apps/example/agent/conversations/conversation/requests/original-request" };
const identity = { conversation_id: receipt.conversation_id, request_id: receipt.request_id };
const identityHeaders = { "X-Octopus-Conversation-Id": receipt.conversation_id, "X-Octopus-Request-Id": receipt.request_id };
const firstFrame = { type: "conversation", ...identity };
const frame = (event: object) => `data: ${JSON.stringify(event)}\n\n`;

async function client(fetchImpl: typeof fetch, selectedBaseUrl = baseUrl) {
  const source = await readFile(resolve("../server/app_agent_client.js"), "utf8");
  const sdk = await import(/* @vite-ignore */ `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`);
  return sdk.createAgentClient({ baseUrl: selectedBaseUrl, fetchImpl });
}

it("recovers a JSON response timeout with one GET of the original request and no second POST", async () => {
  const fetch = vi.fn<typeof globalThis.fetch>()
    .mockResolvedValueOnce(Response.json({ detail: receipt }, { status: 504 }))
    .mockResolvedValueOnce(Response.json({ conversation_id: "conversation", request_id: "original-request", state: "completed", reply: "Original result" }));
  const sdk = await client(fetch);
  const result = await sdk.ask({ message: "Perform once" });
  expect(result.code).toBe("response_wait_timeout");
  expect(result.operation_terminal).toBe(false);
  expect(result.observation).toMatchObject({ state: "completed", request_id: "original-request", reply: "Original result" });
  expect(fetch.mock.calls.map(([url, options]) => [String(url), options?.method])).toEqual([
    [baseUrl + "ask", "POST"], ["http://localhost" + receipt.status_url, "GET"],
  ]);
});

it.each([
  ["chat", "/octopus+local", "/octopus%2Blocal"],
  ["chat", "", "/octopus"],
  ["ask", "", "/octopus"],
  ["chat", "/octopus", ""],
] as const)("queries the original %s base %s when the receipt advertises %s", async (operation, basePrefix, receiptPrefix) => {
  const base = `http://localhost${basePrefix}/apps/example/agent/`;
  const offered = { ...receipt, status_url: receiptPrefix + receipt.status_url };
  const fetch = vi.fn<typeof globalThis.fetch>()
    .mockResolvedValueOnce(operation === "ask" ? Response.json({ detail: offered }, { status: 504 }) :
      new Response(frame(firstFrame) + frame({ type: "error", ...offered }), { headers: identityHeaders }))
    .mockResolvedValueOnce(Response.json({ ...identity, state: "completed" }));
  const sdk = await client(fetch, base);
  await expect(sdk[operation]({ message: "Perform once" })).resolves.toMatchObject({
    ...offered, observation: { ...identity, state: "completed" },
  });
  expect(fetch.mock.calls.map(([url, options]) => [String(url), options?.method])).toEqual([
    [base + operation, "POST"], ["http://localhost" + basePrefix + receipt.status_url, "GET"],
  ]);
});

it("closes a chunked SSE observation before querying the same request once", async () => {
  const order: string[] = [];
  const cancel = vi.fn(() => { order.push("reader closed"); });
  const wire = new TextEncoder().encode([
    { type: "conversation", conversation_id: "conversation", request_id: "original-request" },
    { type: "delta", request_id: "original-request", text: "中文分块" },
    { type: "error", ...receipt },
  ].map((frame) => `event: ${frame.type}\r\ndata: ${JSON.stringify(frame)}\r\n\r\n`).join(""));
  const stream = new ReadableStream({ start(controller) {
    for (let index = 0; index < wire.length; index += 3) controller.enqueue(wire.slice(index, index + 3));
  }, cancel });
  const fetch = vi.fn<typeof globalThis.fetch>(async (_url, options) => {
    order.push(options?.method ?? "unspecified");
    return options?.method === "POST" ? new Response(stream, { headers: { "Content-Type": "text/event-stream" } }) :
      Response.json({ conversation_id: "conversation", request_id: "original-request", state: "running", waiting_for_input: true });
  });
  const sdk = await client(fetch), onEvent = vi.fn();
  const result = await sdk.chat({ message: "Perform once" }, { onEvent });
  expect(result.code).toBe("response_wait_timeout");
  expect(result.observation).toMatchObject({ state: "running", waiting_for_input: true });
  expect(onEvent.mock.calls.map(([event]) => event.type)).toEqual(["conversation", "delta", "error"]);
  expect(onEvent.mock.calls[1][0].text).toBe("中文分块");
  expect(order).toEqual(["POST", "reader closed", "GET"]);
  expect(cancel).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[1][0].toString()).toBe("http://localhost" + receipt.status_url);
});

it("retains the timeout receipt when reader cleanup and the status GET reject with an opaque reason", async () => {
  const reason = Object.freeze(new Proxy(new DOMException("Stopped", "AbortError"), {}));
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(frame(firstFrame) + frame({ type: "error", ...receipt })));
    },
    cancel() { throw reason; },
  });
  const fetch = vi.fn<typeof globalThis.fetch>()
    .mockResolvedValueOnce(new Response(stream))
    .mockRejectedValueOnce(reason);
  const sdk = await client(fetch);
  await expect(sdk.chat({})).resolves.toMatchObject({
    ...receipt, reader_error: expect.any(String), observation_error: expect.any(String),
  });
  expect(stream.locked).toBe(false);
  expect(fetch.mock.calls.map(([, init]) => init?.method)).toEqual(["POST", "GET"]);
});

it.each(["network", "unknown", "invalid-reference", "identity-mismatch"])(
  "keeps the original response receipt when its status read is %s", async (failure) => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(Response.json({ detail: receipt }, { status: 504 }));
    if (failure === "network") fetch.mockRejectedValueOnce(new TypeError("Network unavailable"));
    else if (failure === "invalid-reference") fetch.mockResolvedValueOnce(Response.json({ detail: "Invalid answer reference" }, { status: 409 }));
    else fetch.mockResolvedValueOnce(Response.json({ conversation_id: "conversation",
      request_id: failure === "identity-mismatch" ? "another-request" : "original-request", state: "unknown" }));
    const sdk = await client(fetch);
    const result = await sdk.ask({ message: "Perform once" });
    expect(result).toMatchObject(receipt);
    if (failure === "unknown") expect(result.observation.state).toBe("unknown");
    else expect(result.observation_error).toEqual(expect.any(String));
    expect(fetch.mock.calls.map(([, options]) => options?.method)).toEqual(["POST", "GET"]);
  });

const conflictingUrls = [
  `https://another-origin.example${receipt.status_url}`,
  `/octopus${receipt.status_url.replace("/example/", "/another-app/")}`,
  `/octopus${receipt.status_url.replace("/conversations/conversation/", "/conversations/another-conversation/")}`,
  `/octopus${receipt.status_url.replace("/original-request", "/another-request")}`,
  `/octopus${receipt.status_url}?unexpected=1`,
];

it.each(conflictingUrls)("rejects a conflicting recovery URL before querying status (%s)", async (status_url) => {
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(Response.json({
    detail: { ...receipt, status_url },
  }, { status: 504 }));
  const result = await (await client(fetch)).ask({ message: "Perform once" });
  expect(result).toMatchObject({ code: "response_wait_timeout", request_id: "original-request", operation_terminal: false });
  expect(result.observation_error).toMatch(/original application request/);
  expect(fetch).toHaveBeenCalledTimes(1);
});

it.each(["identity headers and no first frame", "only a complete first frame", "both identity channels"])(
  "can read the original status after disconnect with %s", async (channel) => {
  const wire = channel === "identity headers and no first frame" ? null : frame(firstFrame);
  const headers = channel === "only a complete first frame" ? {} : identityHeaders;
  const fetch = vi.fn<typeof globalThis.fetch>()
    .mockResolvedValueOnce(new Response(wire, { headers }))
    .mockResolvedValueOnce(Response.json({ ...identity, state: "completed" }));
  const sdk = await client(fetch);
  const error = await sdk.chat({ message: "Perform once" }).catch((failure: unknown) => failure);
  expect(error).toMatchObject({ receipt: { ...identity, operation_terminal: false } });
  await expect(sdk.status((error as { receipt: object }).receipt)).resolves.toMatchObject({ state: "completed" });
  expect(fetch.mock.calls.map(([url, options]) => [String(url), options?.method])).toEqual([
    [baseUrl + "chat", "POST"], ["http://localhost" + receipt.status_url, "GET"],
  ]);
});

it.each(["incomplete first frame", "incomplete response headers", "transport failed before headers"])(
  "keeps the original operation unknown when identity is unavailable (%s)", async (channel) => {
    const fetch = vi.fn<typeof globalThis.fetch>();
    if (channel === "transport failed before headers") fetch.mockRejectedValueOnce(new TypeError("Connection closed"));
    else if (channel === "incomplete response headers") {
      fetch.mockResolvedValueOnce(new Response(null, { headers: { "X-Octopus-Request-Id": identity.request_id } }));
    } else fetch.mockResolvedValueOnce(new Response(frame(firstFrame).slice(0, -1)));
    const sdk = await client(fetch);
    const error = await sdk.chat({ message: "Perform once" }).catch((failure: unknown) => failure);
    expect(error).toHaveProperty("receipt", { operation_terminal: false });
    await expect(sdk.status((error as { receipt: object }).receipt)).rejects.toThrow(/identity is unavailable/);
    expect(fetch.mock.calls.map(([, options]) => options?.method)).toEqual(["POST"]);
  },
);

it.each([
  ["conversation_id", { ...firstFrame, conversation_id: "another-conversation" }],
  ["request_id", { ...firstFrame, request_id: "another-request" }],
])("rejects conflicting response header and first-frame %s", async (_field, offered) => {
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(new Response(frame(offered), { headers: identityHeaders }));
  const sdk = await client(fetch), onEvent = vi.fn();
  const error = await sdk.chat({ message: "Perform once" }, { onEvent }).catch((failure: unknown) => failure);
  expect(error).toMatchObject({ code: "sse_protocol_error", receipt: { operation_terminal: false } });
  await expect(sdk.status((error as { receipt: object }).receipt)).rejects.toThrow(/identity is unavailable/);
  expect(onEvent).not.toHaveBeenCalled();
  expect(fetch.mock.calls.map(([, options]) => options?.method)).toEqual(["POST"]);
});

it.each([
  ["malformed first frame", { ...identityHeaders }, { ...firstFrame, conversation_id: "another-conversation", request_id: "not/a/request" }],
  ["incomplete response headers", { "X-Octopus-Conversation-Id": "another-conversation" }, firstFrame],
] as const)("rejects a valid conflicting field from %s", async (_source, headers, offered) => {
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(new Response(frame(offered), { headers }));
  const sdk = await client(fetch), onEvent = vi.fn();
  const error = await sdk.chat({ message: "Perform once" }, { onEvent }).catch((failure: unknown) => failure);
  expect(error).toHaveProperty("code", "sse_protocol_error");
  expect(error).toHaveProperty("receipt", { operation_terminal: false });
  await expect(sdk.status((error as { receipt: object }).receipt)).rejects.toThrow(/identity is unavailable/);
  expect(onEvent).not.toHaveBeenCalled();
  expect(fetch.mock.calls.map(([, options]) => options?.method)).toEqual(["POST"]);
});

it.each([
  { request_id: "not/a/request" },
  { status_url: receipt.status_url },
])("keeps a complete response-header identity if the first frame is invalid but has no conflicting field (%j)", async (fields) => {
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(new Response(
    frame({ type: "conversation", conversation_id: identity.conversation_id, ...fields }), { headers: identityHeaders },
  ));
  const sdk = await client(fetch);
  await expect(sdk.chat({ message: "Perform once" })).rejects.toHaveProperty("receipt", {
    ...identity, operation_terminal: false,
  });
  expect(fetch.mock.calls.map(([, options]) => options?.method)).toEqual(["POST"]);
});

const requestHeader = { "X-Octopus-Request-Id": identity.request_id };
it.each([
  ...[...conflictingUrls, "", [receipt.status_url]].map(status_url => ({ type: "conversation", headers: identityHeaders, status_url })),
  ...conflictingUrls.map(status_url => ({ type: "conversation", headers: requestHeader, status_url })),
  { type: "delta", headers: requestHeader, status_url: receipt.status_url.replace("/original-request", "/other") },
])("rejects an invalid recovery URL before delivering an incomplete event (%j)", async ({ type, headers, status_url }) => {
  const event = { type, conversation_id: identity.conversation_id, status_url };
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(new Response(frame(event), { headers }));
  const sdk = await client(fetch), onEvent = vi.fn();
  const error = await sdk.chat({}, { onEvent }).catch((e: unknown) => e);
  expect(error.code).toBe("sse_protocol_error");
  expect(error.receipt).toEqual({ operation_terminal: false });
  expect(onEvent).not.toHaveBeenCalled();
  await expect(sdk.status(error.receipt)).rejects.toThrow(/identity is unavailable/);
  expect(fetch).toHaveBeenCalledTimes(1);
});

it.each([undefined, receipt.status_url])("does not assemble partial identities or trust a matching URL (%s)", async (status_url) => {
  const event = { type: "conversation", conversation_id: identity.conversation_id, status_url };
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(new Response(frame(event), { headers: requestHeader }));
  const sdk = await client(fetch);
  const error = await sdk.chat({}).catch((e: unknown) => e);
  expect(error).not.toHaveProperty("code");
  expect(error.receipt).toEqual({ operation_terminal: false });
  await expect(sdk.status(error.receipt)).rejects.toThrow(/identity is unavailable/);
  expect(fetch).toHaveBeenCalledTimes(1);
});

it.each([
  { ...receipt, conversation_id: "another-conversation" },
  { ...receipt, status_url: "/apps/example/agent/conversations/conversation/requests/another-request" },
])("rejects a timeout frame that changes the confirmed response identity or URL", async (offered) => {
  const wire = frame(firstFrame) + frame({ type: "error", ...offered });
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(new Response(wire, { headers: identityHeaders }));
  const sdk = await client(fetch);
  const error = await sdk.chat({ message: "Perform once" }).catch((failure: unknown) => failure);
  expect(error).toHaveProperty("code", "sse_protocol_error");
  expect(error).toHaveProperty("receipt", { operation_terminal: false });
  expect(fetch.mock.calls.map(([, options]) => options?.method)).toEqual(["POST"]);
});

it.each([
  ["shared", "writable"], ["shared", "frozen"],
  ["shared", "opaque"],
  ["separate", "writable"], ["separate", "frozen"],
])("isolates cancelled streams with %s signals and %s reasons", async (signals, reasons) => {
  const first = new AbortController();
  const second = signals === "shared" ? first : new AbortController();
  const other = { conversation_id: "other", request_id: "second-request" };
  const response = (ids: typeof identity, signal: AbortSignal) => new Response(new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(frame({ type: "conversation", ...ids })));
      signal.addEventListener("abort", () => controller.error(signal.reason));
    },
  }));
  const fetch = vi.fn<typeof globalThis.fetch>()
    .mockImplementationOnce(async (_, init) => response(identity, init!.signal!))
    .mockImplementationOnce(async (_, init) => response(other, init!.signal!))
    .mockResolvedValueOnce(Response.json(identity))
    .mockResolvedValueOnce(Response.json(other));
  const sdk = await client(fetch);
  const readyA = deferred<void>(), readyB = deferred<void>(), releaseB = deferred<void>();
  const a = sdk.chat({}, { signal: first.signal, onEvent: () => readyA.resolve() }).catch((e: unknown) => e);
  const b = sdk.chat({}, { signal: second.signal, onEvent: () => {
    readyB.resolve();
    return releaseB.promise;
  } }).catch((e: unknown) => e);
  await Promise.all([readyA.promise, readyB.promise]);
  const stopped = new DOMException("Stopped", "AbortError");
  const reason = reasons === "opaque" ? Object.freeze(new Proxy(stopped, {})) : stopped;
  if (reasons === "frozen") Object.freeze(reason);
  first.abort(reason);
  if (second !== first) second.abort(reason);
  const errorA = await a;
  expect(errorA.receipt).toEqual({ ...identity, operation_terminal: false });
  releaseB.resolve();
  const errorB = await b;
  expect(errorA.receipt).toEqual({ ...identity, operation_terminal: false });
  expect(errorB.receipt).toEqual({ ...other, operation_terminal: false });
  expect(errorA).not.toBe(errorB);
  for (const error of [errorA, errorB]) {
    expect(error.cause).toBe(reason);
    if (reasons !== "opaque") expect(error.name).toBe("AbortError");
  }
  expect(reason).not.toHaveProperty("receipt");
  await sdk.status(errorA.receipt);
  await sdk.status(errorB.receipt);
  expect(fetch.mock.calls.map(([url, init]) => [String(url), init?.method])).toEqual([
    [baseUrl + "chat", "POST"], [baseUrl + "chat", "POST"],
    ["http://localhost" + receipt.status_url, "GET"],
    [baseUrl + "conversations/other/requests/second-request", "GET"],
  ]);
});

it("keeps the stream receipt if the callback throws an error with an unreadable message", async () => {
  const cause = Object.defineProperty(new Error(), "message", { get() { throw new Error("Unavailable"); } });
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(new Response(frame(firstFrame)));
  const sdk = await client(fetch);
  const failure = await sdk.chat({}, { onEvent: () => { throw cause; } }).catch((e: unknown) => e);
  expect(failure.receipt).toEqual({ ...identity, operation_terminal: false });
  expect(failure.cause).toBe(cause);
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("keeps a pre-header abort unknown when the same reason interrupted an identified stream", async () => {
  const abort = new AbortController();
  const reason = Object.assign(new Error("Stopped"), { code: "sse_protocol_error" });
  const fetch = vi.fn<typeof globalThis.fetch>()
    .mockResolvedValueOnce(new Response(frame(firstFrame)))
    .mockImplementationOnce(async (_, init) => { throw init!.signal!.reason; })
    .mockResolvedValueOnce(Response.json(identity));
  const sdk = await client(fetch);
  const first = await sdk.chat({}, { signal: abort.signal, onEvent: () => {
    abort.abort(reason);
    abort.signal.throwIfAborted();
  } }).catch((e: unknown) => e);
  const second = await sdk.chat({}, { signal: abort.signal }).catch((e: unknown) => e);
  expect(first.receipt).toEqual({ ...identity, operation_terminal: false });
  expect(second.receipt).toEqual({ operation_terminal: false });
  expect(second.cause).toBe(reason);
  expect(second).not.toHaveProperty("code");
  expect(reason).not.toHaveProperty("receipt");
  await expect(sdk.status(second.receipt)).rejects.toThrow(/identity is unavailable/);
  await expect(sdk.status(first.receipt)).resolves.toEqual(identity);
  expect(fetch.mock.calls.map(([, init]) => init?.method)).toEqual(["POST", "POST", "GET"]);
});

it.each(["network-error", "abort", "frozen-abort"])("keeps the original request and exception after a stream %s", async (failure) => {
  const aborted = failure !== "network-error";
  const original = aborted ? new DOMException("Original observation aborted", "AbortError") : new TypeError("Original network error");
  if (failure === "frozen-abort") Object.freeze(original);
  const abort = new AbortController();
  const wire = `data: ${JSON.stringify({ type: "conversation", conversation_id: "conversation", request_id: "original-request" })}\n\n`;
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(wire));
      abort.signal.addEventListener("abort", () => controller.error(abort.signal.reason));
    },
    pull(controller) {
      if (aborted) abort.abort(original);
      else controller.error(original);
    },
  });
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(new Response(stream));
  const sdk = await client(fetch);
  const error = await sdk.chat({ message: "Perform once" }, aborted ? { signal: abort.signal } : {}).catch((error: unknown) => error);
  expect(error).not.toBe(original);
  expect(error.cause).toBe(original);
  expect(error).toMatchObject({ name: original.name, message: original.message });
  expect(original).not.toHaveProperty("receipt");
  expect(error).toMatchObject({ receipt: { conversation_id: "conversation", request_id: "original-request", operation_terminal: false } });
  expect(stream.locked).toBe(false);
  expect(fetch).toHaveBeenCalledTimes(1);
  if (aborted) expect(fetch.mock.calls[0][1]?.signal).toBe(abort.signal);
});

it.each(["ask", "chat", "status"])("uses the product API base without a trailing slash for %s", async (operation) => {
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(operation === "chat" ? new Response(
    `data: ${JSON.stringify({ type: "conversation", conversation_id: "conversation", request_id: "original-request" })}\n\n` +
    `data: ${JSON.stringify({ type: "done", request_id: "original-request" })}\n\n`,
  ) : Response.json({ conversation_id: "conversation", request_id: "original-request", state: "completed", reply: "Original result" }));
  const sdk = await client(fetch, "http://localhost/apps/example/agent");
  if (operation === "status") await sdk.status(receipt);
  else await sdk[operation]({ message: "Perform once" });
  expect(fetch.mock.calls.map(([url, init]) => [String(url), init?.method])).toEqual([[
    operation === "status" ? "http://localhost/apps/example/agent/conversations/conversation/requests/original-request" :
      `http://localhost/apps/example/agent/${operation}`, operation === "status" ? "GET" : "POST",
  ]]);
});
