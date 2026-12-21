"""Test-only observation of complete Wiki tool replies on the callback host."""

import base64
import hashlib
import json

from mcp.types import CallToolResult

from server.mcp_identity import current_scope
from tests.wiki_baseline import returned_ranges


def final_result(rpc_id, media, raw, *, evidence=None):
    if media == "text/event-stream":
        frames = raw.decode().replace("\r\n", "\n").replace("\r", "\n").split("\n\n")
        if frames.pop().strip():
            return None
        messages = []
        for frame in frames:
            data = "\n".join(line[5:].lstrip(" ") for line in frame.split("\n") if line.startswith("data:"))
            if data:
                messages.append(json.loads(data))
    elif media == "application/json":
        messages = [json.loads(raw)]
    else:
        return None
    replies = [msg for msg in messages if isinstance(msg, dict) and type(msg.get("id")) is type(rpc_id)
               and msg.get("id") == rpc_id and "method" not in msg]
    if len(replies) != 1 or "error" in replies[0] or replies[0].get("jsonrpc") != "2.0":
        return None
    result = replies[0].get("result")
    if not isinstance(result, dict):
        return None
    projection = CallToolResult.model_validate(result)
    if evidence is not None:
        evidence["sdk_result"] = projection.model_dump(mode="json", by_alias=True, exclude_none=True)
    if result.get("isError", False) is not False:
        return None
    blocks = result.get("content")
    if not isinstance(blocks, list) or len(blocks) != 1 or blocks[0].get("type") != "text":
        return None
    body = json.loads(blocks[0]["text"])
    if not isinstance(body, dict) or "error" in body or result.get("structuredContent", body) != body:
        return None
    return body


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def received_calls(probe):
    """Project completed evidence by client item, independently of stream close order.

    Codex reports the item and its result but no MCP transport or JSON-RPC ID.
    Matching server bodies corroborate a receipt without identifying its RPC.
    """
    deliveries = []
    for index, receipt in enumerate(probe.client_receipts):
        matches = [i for i, call in enumerate(probe.call_trace) if "response" in call
                   and all(call.get(key) == value for key, value in receipt["identity"].items())
                   and call["operation"] == receipt["operation"] and call["arguments_sha256"] == receipt["arguments_sha256"]
                   and call["content_sha256"] == receipt["content_sha256"]
                   and (not receipt["structured_sha256"] or call["response_sha256"] == receipt["structured_sha256"])]
        if not matches:
            continue
        # Identical text blocks decode to the same body, even when several
        # requests qualify. Only the SDK peer supplies a specific wire key.
        identity = receipt["identity"]
        exact = "transport" in identity and "rpc_id" in identity and len(matches) == 1
        delivery = dict(identity, operation=receipt["operation"], receipt=index, delivered=True,
                        item_id=receipt["item_id"], native_thread_id=receipt["native_thread_id"],
                        native_turn_id=receipt["native_turn_id"], matching_wire_calls=matches,
                        wire_call=matches[0] if exact else None, source_utf8=[],
                        response=probe.call_trace[matches[0]]["response"])
        for _, doc, part in returned_ranges([delivery]):
            raw = part["content"].encode()
            delivery["source_utf8"].append({"path": doc["path"], "start": part["start"], "end": part["end"],
                                            "bytes": len(raw), "base64": base64.b64encode(raw).decode()})
        deliveries.append(delivery)
    return deliveries


def confirm_receipt(probe, identity, tool, arguments, result, *, item_id=None, thread=None, turn=None):
    if not isinstance(result, dict) or result.get("isError", False) is not False:
        return
    structured = result.get("structuredContent")
    key = dict(identity=identity, item_id=item_id, native_thread_id=thread, native_turn_id=turn)
    receipt = dict(key, operation=tool.replace("_", "-"),
                   arguments_sha256=digest(arguments), content_sha256=digest(result.get("content")),
                   structured_sha256=digest(structured) if structured is not None else None)
    if not any(all(r[k] == value for k, value in key.items()) for r in probe.client_receipts):
        probe.client_receipts.append(receipt)


def observe_client(probe, session, attempt, event):
    if event.type != "tool_result" or event.is_error or session.id != probe.last_session_id:
        return
    item = (event.tool_input or {}).get("native_item")
    if (not isinstance(item, dict) or item.get("type") != "mcpToolCall" or item.get("server") != "wiki"
            or item.get("status") != "completed" or item.get("error") is not None or not item.get("id")):
        return
    identity = dict(session_id=session.id, request_id=getattr(session._run.settlement, "request_id", None),
                    attempt_id=attempt.attempt_id, run=attempt.backend.run_lease_id)
    if not all(identity.values()) or not event.host_tool_key:
        return
    request, attempt_id, thread, turn, item_id = event.host_tool_key
    if (request, attempt_id, item_id) != (identity["request_id"], identity["attempt_id"], item["id"]):
        return
    confirm_receipt(probe, identity, item["tool"], item["arguments"], item.get("result"),
                    item_id=item_id, thread=thread, turn=turn)


class WikiDelivery:
    def __init__(self, app, probe):
        self.app = app
        self.probe = probe

    async def __call__(self, scope, receive, send):
        if scope.get("method") != "POST" or scope.get("path") != "/mcp/wiki/mcp":
            return await self.app(scope, receive, send)
        request, response = bytearray(), bytearray()
        call = None
        media = ""

        async def observe_request():
            nonlocal call
            message = await receive()
            if message["type"] == "http.request":
                request.extend(message.get("body", b""))
                if not message.get("more_body"):
                    # The mount has checked signature, current run and transport ownership.
                    owner = current_scope()
                    if owner and owner.session_id == self.probe.last_session_id and owner.user_id == self.probe.user_id:
                        try:
                            rpc = json.loads(request)
                            if rpc.get("method") == "tools/call" and type(rpc.get("id")) in (int, str):
                                transport = dict(scope["headers"]).get(b"mcp-session-id", b"")
                                session = self.probe.manager.get_session(owner.session_id)
                                settlement = session._run.settlement if session else None
                                call = {"session_id": owner.session_id, "run": owner.run_lease_id,
                                        "request_id": getattr(settlement, "request_id", None),
                                        "attempt_id": getattr(settlement, "attempt_id", None),
                                        "transport": hashlib.sha256(transport).hexdigest(), "rpc_id": rpc["id"],
                                        "operation": rpc["params"]["name"].replace("_", "-"),
                                        "arguments_sha256": digest(rpc["params"].get("arguments", {})),
                                        "wire_complete": False}
                                self.probe.call_trace.append(call)
                        except (ValueError, AttributeError, TypeError, KeyError):
                            pass
            return message

        async def observe_response(message):
            nonlocal media
            if call is not None and message["type"] == "http.response.start":
                headers = dict(message.get("headers", []))
                media = headers.get(b"content-type", b"").decode("latin1").split(";")[0].lower()
                call.update(media=media, http_status=message["status"])
            if call is not None and message["type"] == "http.response.body":
                response.extend(message.get("body", b""))
            await send(message)
            if call is not None and message["type"] == "http.response.body" and not message.get("more_body"):
                call["wire_complete"] = True

        try:
            await self.app(scope, observe_request, observe_response)
        finally:
            if call is not None:
                call.update(wire_bytes=len(response), wire_base64=base64.b64encode(response).decode())
                if call["wire_complete"] and call.get("http_status") == 200:
                    try:
                        body = final_result(call["rpc_id"], media, response, evidence=call)
                    except (ValueError, TypeError, KeyError, AttributeError):
                        body = None
                    if body is not None:
                        call.update(response=body, content_sha256=digest(call["sdk_result"]["content"]),
                                    response_sha256=digest(body))
