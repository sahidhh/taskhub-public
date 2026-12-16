"""Outbox logic: what to send next and what to do with the answers. Pure, stdlib only.

An op is a dict: {op_id, kind: "create"|"set", task, field?, ...}.
An answer is {op_id, status, result}: status is "ok", "conflict" or "rejected:<reason>".
A parked entry is {op, status, answer}: an op that the user must resolve (Keep Hub, Keep mine, Retry, Discard).

Rules:
- A parked conflict blocks only later ops on the same task and the same field. They stay queued, in order.
- A rejected create blocks its task: later ops on that task are never sent. They become dropped dependents
  (shown under the failed create, "Discard all").
- Any other rejection (invalid, deleted, forbidden, ...) is parked for the user but blocks nothing.
- An op without an answer (network error, 5xx) stays queued, in its place.
Same rules as the vectors in schema/vectors/outbox.json.
"""

MAX_OPS = 40  # LIMITS.opsPerRequest in schema/limits.json


def _failed_create_tasks(parked):
    return {
        e["op"]["task"]
        for e in parked
        if e["op"]["kind"] == "create" and e["status"].startswith("rejected:")
    }


def _conflict_keys(parked):
    return {
        (e["op"]["task"], e["op"].get("field"))
        for e in parked
        if e["status"] == "conflict" and e["op"]["kind"] == "set"
    }


def next_batch(queue, parked, max=MAX_OPS):
    """Ops to send now: queue order, at most `max`, skipping blocked ops. The inputs are not changed."""
    failed = _failed_create_tasks(parked)
    held = _conflict_keys(parked)
    batch = []
    for op in queue:
        if len(batch) >= max:
            break
        if op["kind"] == "set" and op["task"] in failed:
            continue
        if op["kind"] == "set" and (op["task"], op.get("field")) in held:
            continue
        batch.append(op)
    return batch


def apply_answers(queue, parked, sent, answers):
    """Return (queue, parked, dropped_dependents) after the hub answered `sent`. The inputs are not changed."""
    sent_ids = {op["op_id"] for op in sent}
    new_queue = []
    new_parked = list(parked)
    dropped = []
    for op in queue:
        answer = answers.get(op["op_id"]) if op["op_id"] in sent_ids else None
        if answer is None:
            new_queue.append(op)
            continue
        status = answer["status"]
        if status == "ok":
            continue
        if status == "rejected:parent_failed":
            dropped.append(op)
        elif status == "conflict" or status.startswith("rejected:"):
            new_parked.append({"op": op, "status": status, "answer": answer})
        else:
            raise ValueError(f"unknown answer status: {status!r}")
    failed = _failed_create_tasks(new_parked)
    kept = []
    for op in new_queue:
        if op["kind"] == "set" and op["task"] in failed:
            dropped.append(op)
        else:
            kept.append(op)
    return kept, new_parked, dropped
