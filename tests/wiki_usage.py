"""Reconcile one isolated question's responses with independent CLI counters."""

from collections import Counter, defaultdict


def counts(row):
    if not isinstance(row, dict):
        return None
    pair = row.get("input_tokens"), row.get("output_tokens")
    if any(type(n) is not int or n < 0 for n in pair):
        return None
    for key, limit in zip(("cached_input_tokens", "reasoning_tokens"), pair, strict=True):
        part = row.get(key)
        if part is not None and (type(part) is not int or not 0 <= part <= limit):
            return None
    if "total_tokens" in row and row["total_tokens"] != sum(pair):
        return None
    return pair


def round_tokens(report):
    """Only count uniquely scoped responses. Snapshots accumulate per thread."""
    if not report["answer"]:
        return None
    context = report["input_context"] or {}
    refs = [context.get("original_answer_ref", report["answer_ref"]), report["answer_ref"]]
    refs.extend(link.get("answer_ref") for link in report["linked_returns"])
    if not all(ref and ref.get("request_id") and ref.get("attempt_id") for ref in refs):
        return None
    required = {(ref["request_id"], ref["attempt_id"]) for ref in refs}
    requests = {request for request, _ in required}
    responses, snapshots, runs, cli = {}, {}, {}, {}
    attempts = set()
    native = report["native_model_observations"]
    app_server = any(row.get("transport") == "app-server" or row.get("kind") in {"codex_run", "codex_native_usage"}
                     for row in native)
    leases = {}
    for row in native + report["usage_observations"]:
        attempt = row.get("request_id"), row.get("attempt_id")
        if row.get("session_id") != report["session_id"] or attempt[0] not in requests or not attempt[1]:
            return None
        attempts.add(attempt)
        kind = row.get("kind")
        if app_server and kind is not None:
            lease = row.get("run")
            if not lease or leases.setdefault(attempt, lease) != lease:
                return None
        if kind == "codex_run":
            if (row.get("metrics_collection_complete") is not True or row.get("metrics_capacity_drops") != 0
                    or row.get("metrics_unavailable") != 0 or attempt in runs and runs[attempt] != row):
                return None
            runs[attempt] = row
            continue
        if kind is None:
            raw = row.get("raw")
            usage = raw.get("usage") if isinstance(raw, dict) else None
            if usage is not None:
                pair = counts(usage)
                if pair is None or cli.setdefault(attempt, pair) != pair:
                    return None
            continue
        if kind == "codex_native_usage" and row.get("historical") is True:
            continue
        thread, turn = row.get("native_thread_id"), row.get("native_turn_id")
        key = attempt, thread, turn
        pair = counts(row)
        if not thread or not turn or pair is None:
            return None
        if kind == "codex_response":
            identifier = row.get("response_id")
            scope = row.get("scope")
            if not identifier or scope not in {"root", "child"}:
                return None
            record = key, scope, pair
            if responses.setdefault(identifier, record) != record:
                return None
        elif (kind == "codex_native_usage" and row.get("source") == "provider_cumulative_snapshot"
              and row.get("historical") is False and row.get("total_tokens") == sum(pair)):
            snapshots[key] = pair
        else:
            return None

    inputs, outputs = Counter(), Counter()
    roots, children = defaultdict(set), defaultdict(set)
    for key, scope, (received, generated) in responses.values():
        attempt, thread, turn = key
        inputs[key] += received
        outputs[key] += generated
        (roots if scope == "root" else children)[attempt].add((thread, turn))
    if not required <= attempts or attempts != set(roots) or any(len(turns) != 1 for turns in roots.values()):
        return None
    for ref in refs:
        retries = (ref.get("terminal") or {}).get("recovery", {})
        if sum(request == ref["request_id"] for request, _ in attempts) < 1 + sum(retries.values()):
            return None
    for attempt, run in runs.items():
        if (roots[attempt] != {(run.get("root_thread_id"), run.get("root_turn_id"))}
                or len(children[attempt]) != run.get("child_turns")):
            return None
    if app_server:
        # Matching root counters alone cannot rule out an unobserved child.
        if runs.keys() != attempts or snapshots.keys() != inputs.keys():
            return None
        cumulative_in, cumulative_out = Counter(), Counter()
        for key, total in snapshots.items():
            thread = key[1]
            cumulative_in[thread] += inputs[key]
            cumulative_out[thread] += outputs[key]
            if total != (cumulative_in[thread], cumulative_out[thread]):
                return None
    elif cli.keys() != attempts:
        return None
    for attempt, total in cli.items():
        if total != tuple(sum(counter[key] for key in inputs if key[0] == attempt) for counter in (inputs, outputs)):
            return None
    return inputs.total() + outputs.total()
