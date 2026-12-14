/** App-scoped HTTP client. Response expiry observes the original request once. */
export function createAgentClient({ baseUrl, fetchImpl = globalThis.fetch.bind(globalThis), headers = {} } = {}) {
  const base = new URL(baseUrl ?? "./", import.meta.url);
  if (!base.pathname.endsWith("/")) base.pathname += "/";
  const request = (url, init) => {
    const selectedHeaders = new Headers(headers);
    new Headers(init.headers).forEach((value, key) => selectedHeaders.set(key, value));
    return fetchImpl(url, { credentials: "same-origin", ...init, headers: selectedHeaders });
  };

  function validId(id) {
    return typeof id === "string" && /^[a-zA-Z0-9_-]+$/.test(id);
  }

  function identityOf({ conversation_id, request_id }) {
    if (validId(conversation_id) && validId(request_id)) return { conversation_id, request_id };
  }

  function conflictingFields(left, right) {
    return ["conversation_id", "request_id"].some(key =>
      validId(left[key]) && validId(right[key]) && left[key] !== right[key]);
  }

  function agentRoute(pathname) {
    // Browser and loopback mounts can differ. Keep the application binding.
    return pathname.match(/\/apps\/[^/]+\/agent\/$/)?.[0] ?? pathname;
  }

  function checkRecoveryUrl(url, ...sources) {
    if (url == null) return;
    if (typeof url !== "string") throw new Error("The recovery URL must be a string.");
    const offered = new URL(url, base);
    const [, mount, conversation_id, request_id] =
      offered.pathname.match(/^(.*\/)conversations\/([^/]+)\/requests\/([^/]+)$/) ?? [];
    const route = identityOf({ conversation_id, request_id });
    // The URL can contradict partial evidence, but never supplies a missing ID.
    if (offered.origin !== base.origin || offered.username || offered.password || offered.search || offered.hash ||
        !route || agentRoute(mount) !== agentRoute(base.pathname) ||
        sources.some(fields => conflictingFields(route, fields))) {
      throw new Error("The recovery URL does not identify the original application request.");
    }
  }

  function statusUrl(receipt) {
    if (!identityOf(receipt)) {
      throw new Error("The original request identity is unavailable. Do not repeat the operation automatically.");
    }
    checkRecoveryUrl(receipt.status_url, receipt);
    return new URL(`conversations/${encodeURIComponent(receipt.conversation_id)}/requests/${encodeURIComponent(receipt.request_id)}`, base);
  }

  function responseError(response, body) {
    const detail = body?.detail ?? body;
    return Object.assign(new Error(typeof detail === "string" ? detail : detail?.message ?? `Request failed (${response.status})`),
      { status: response.status, detail });
  }

  async function status(receipt, { signal } = {}) {
    const response = await request(statusUrl(receipt), { method: "GET", signal });
    const body = await response.json();
    if (!response.ok) throw responseError(response, body);
    if (body.conversation_id !== receipt.conversation_id || body.request_id !== receipt.request_id) {
      throw new Error("Status did not confirm the original request identity.");
    }
    return body;
  }

  function failureDetails(cause) {
    // Even reading a caller-supplied reason can throw. Diagnostics must not replace the receipt.
    try {
      const { name, message } = cause ?? {};
      return { name: typeof name === "string" ? name : "Error",
        message: typeof message === "string" ? message : String(cause) };
    } catch {
      return { name: "Error", message: "The response observation failed." };
    }
  }

  async function recover(receipt, { signal } = {}) {
    try {
      const querySignal = AbortSignal.any([AbortSignal.timeout(10_000), ...(signal ? [signal] : [])]);
      return { ...receipt, observation: await status(receipt, { signal: querySignal }) };
    } catch (error) {
      // The original wait receipt remains usable when this one read fails.
      return { ...receipt, observation_error: failureDetails(error).message };
    }
  }

  async function ask(input, options = {}) {
    const response = await request(new URL("ask", base), { method: "POST", signal: options.signal,
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(input) });
    const body = await response.json();
    if (response.status === 504 && body?.detail?.code === "response_wait_timeout") {
      return recover({ type: "error", ...body.detail }, options);
    }
    if (!response.ok) throw responseError(response, body);
    return body;
  }

  function observationFailure(cause, identity) {
    // Several observations can reject with the same AbortSignal.reason.
    const { name, message } = failureDetails(cause);
    const failure = new Error(message, { cause });
    failure.name = name;
    failure.receipt = { ...identity, operation_terminal: false };
    return failure;
  }

  async function readChat(response, onEvent) {
    const headerFields = {
      conversation_id: response.headers.get("X-Octopus-Conversation-Id"),
      request_id: response.headers.get("X-Octopus-Request-Id"),
    };
    let identity = identityOf(headerFields);
    let conflict = false;
    const decoder = new TextDecoder();
    let buffer = "", data = [], firstEvent = true, reader, terminal;
    try {
      if (!response.body) throw new Error("The response has no event stream.");
      reader = response.body.getReader();
      while (true) {
        const { value, done } = await reader.read();
        buffer += decoder.decode(value, { stream: !done });
        while (true) {
          const boundary = /\r\n|\r|\n/.exec(buffer);
          if (!boundary || !done && boundary[0] === "\r" && boundary.index === buffer.length - 1) break;
          const line = buffer.slice(0, boundary.index);
          buffer = buffer.slice(boundary.index + boundary[0].length);
          if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
          else if (line === "" && data.length) {
            const event = JSON.parse(data.join("\n"));
            data = [];
            if (!event || typeof event !== "object" || typeof event.type !== "string") {
              throw new Error("The event stream returned an invalid event.");
            }
            const initial = firstEvent && event.type === "conversation";
            firstEvent = false;
            // Each channel must supply a whole pair. Partial fields can still contradict it.
            const firstIdentity = initial ? identityOf(event) : undefined;
            identity ??= firstIdentity;
            try {
              const changed = initial || !identity
                ? conflictingFields(headerFields, event)
                : (event.request_id != null && event.request_id !== identity.request_id) ||
                  (event.conversation_id != null && event.conversation_id !== identity.conversation_id);
              if (changed) throw new Error("The event stream changed its original request identity.");
              checkRecoveryUrl(event.status_url, identity ?? headerFields, event);
            } catch (error) {
              conflict = true;
              throw error;
            }
            if (initial && !firstIdentity) throw new Error("The first frame has no valid original request identity.");
            if (event.type === "done" || event.type === "error") {
              if (!identity) throw new Error("The event stream has no valid original request identity.");
              terminal = { ...event, ...identity };
            }
            if (onEvent) await onEvent(event);
            if (terminal) return terminal;
          }
        }
        if (done) throw new Error("The response ended without a terminal event. Check the original request before sending again.");
      }
    } catch (error) {
      const failure = observationFailure(error, conflict ? undefined : identity);
      if (conflict) failure.code = "sse_protocol_error";
      throw failure;
    } finally {
      try { await reader?.cancel(); }
      catch (error) {
        if (terminal) terminal.reader_error = failureDetails(error).message;
      } finally { reader?.releaseLock(); }
    }
  }

  async function chat(input, options = {}) {
    let response;
    try {
      response = await request(new URL("chat", base), { method: "POST", signal: options.signal,
        headers: { "Content-Type": "application/json" }, body: JSON.stringify(input) });
    } catch (error) {
      throw observationFailure(error);
    }
    if (!response.ok) throw responseError(response, await response.json());
    const terminal = await readChat(response, options.onEvent);
    return terminal.code === "response_wait_timeout" ? recover(terminal, options) : terminal;
  }

  return { ask, chat, status };
}
