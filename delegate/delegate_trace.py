"""Read-only history. Keep prompt material out of snapshots, events and list responses."""
import hashlib
import json
import os
import stat
from contextlib import ExitStack

from .arena_delegate import _call_parse, err

# No argv, stderr, raw event streams, account information or local paths on the wire.
EVENT_FIELDS = {
    "phase": ("status", "phase", "reason"),
    "plan": ("version", "tasks", "pattern", "approved", "quota_context"),
    "budget": ("used", "reserved", "call_limit"),
    "invocation": ("id", "state", "role", "slot_id"),
    "task_status": ("task_id", "status", "attempt", "reason", "slot_id"),
    "artifact": ("id", "kind", "bytes"),
    "output_progress": ("invocation_id", "artifact_id", "published_bytes"),
    "final": ("outcome", "inputs", "gaps"),
    "role_rebound": ("role", "slot_id", "label", "from", "to"),
}
MAX_CAPTURE = 16 * 1024 * 1024


def _purged(conn, did):
    return bool(conn.execute(
        "SELECT 1 FROM delegate_deletions WHERE delegation_id=? AND mode='purge_files' AND state='done' LIMIT 1",
        (did,)).fetchone())


def overview(engine, did):
    with engine.lock:
        d = engine._row(did)
        c = engine.conn
        roles = json.loads(d["roles_json"])
        slots = {s["slot_id"]: (i, s) for i, s in enumerate(roles["Subagents"])}
        events = []
        attempt_reasons = {}
        for row in c.execute("SELECT seq,created_at,kind,payload_json FROM delegate_events "
                             "WHERE delegation_id=? ORDER BY seq", (did,)):
            payload = json.loads(row["payload_json"])
            if row["kind"] == "task_status" and payload.get("status") == "failed" and payload.get("attempt") is not None:
                attempt_reasons[(payload.get("task_id"), payload.get("attempt"))] = payload.get("reason")
            fields = EVENT_FIELDS.get(row["kind"], ())
            events.append({"seq": row["seq"], "at": row["created_at"], "kind": row["kind"],
                           "data": {k: payload[k] for k in fields if k in payload}})
        calls = []
        for inv in c.execute("""
            SELECT i.id, i.epoch, i.plan_version, i.role, i.purpose, i.slot_id, i.task_id,
                   i.attempt, i.tool, i.requested_model, i.actual_model, i.effort, i.state,
                   i.launch_state, i.started_at, i.ended_at, i.exit_code, i.error_json, i.result_json,
                   a.state AS attempt_state, f.id AS artifact_id
            FROM delegate_invocations i
            LEFT JOIN delegate_attempts a ON a.delegation_id=i.delegation_id
                 AND a.task_id=i.task_id AND a.attempt=i.attempt
            LEFT JOIN delegate_artifacts f ON f.delegation_id=i.delegation_id
                 AND f.invocation_id=i.id AND f.kind IN ('result','report')
            WHERE i.delegation_id=? ORDER BY i.rowid""", (did,)):
            call = dict(inv)
            verdict = json.loads(call.pop("result_json") or "{}")
            if inv["purpose"] == "review":              # the verdict of this round, for the attempt history
                call["decision"] = verdict.get("decision")
            index, slot = slots.get(inv["slot_id"], (None, {}))
            call["slot_index"] = index
            call["label"] = slot.get("label", inv["role"])
            err = json.loads(call.pop("error_json") or "{}")
            err_code = err.get("code")
            if err.get("option"):
                call["error_option"] = err["option"]        # which option the tool refused
            if not err_code and call["attempt_state"] == "failed" and call["purpose"] == "execute":
                err_code = attempt_reasons.get((call["task_id"], call["attempt"]))
            call["error"] = err_code
            calls.append(call)
        return {"id": did, "created_at": d["created_at"], "updated_at": d["updated_at"],
                "calls": calls, "events": events, "purged": _purged(c, did)}


def _read(root, *parts):
    """Open fixed, database-owned components without following links, including parents."""
    with ExitStack() as stack:
        fd = None
        for part in (root, *parts[:-1]):
            fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
        leaf = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(leaf, "rb") as stream:
            info = os.fstat(leaf)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("invalid capture")
            data = stream.read(MAX_CAPTURE + 1)
            if len(data) > MAX_CAPTURE:
                raise err(413, "TRACE_TOO_LARGE", "capture exceeds display limit")
            return data


def content(engine, did, iid, part):
    """One invocation only. Never substitute the current plan or recreate a missing prompt."""
    if part not in ("prompt", "output") or not iid.isalnum() or not did.isalnum():
        raise err(404, "NOT_FOUND", "no such call content")
    with engine.lock:
        engine._row(did)
        c = engine.conn
        inv = c.execute("SELECT purpose,tool,state,exit_code,launch_state,role,task_id FROM delegate_invocations "
                        "WHERE delegation_id=? AND id=?", (did, iid)).fetchone()
        if not inv:
            raise err(404, "NOT_FOUND", "no such invocation")
        access = "text_only"                    # the tier this call ran in, as _run_call decided it
        if inv["purpose"] == "execute":
            spec = c.execute("SELECT spec_json FROM delegate_tasks WHERE delegation_id=? AND id=?",
                             (did, inv["task_id"])).fetchone()
            access = engine._task_access(json.loads(engine._row(did)["scope_json"]), inv["role"],
                                         json.loads(spec["spec_json"]) if spec else None)
        purged = _purged(c, did)
        art = c.execute("SELECT id,kind,sha256 FROM delegate_artifacts WHERE delegation_id=? "
                        "AND invocation_id=? AND kind IN ('result','report') AND state='sealed' "
                        "AND purged_at IS NULL", (did, iid)).fetchone()
        adapter = engine.adapters.get(inv["tool"])
    if purged and (part == "prompt" or not art or art["kind"] != "report"):
        raise err(410, "TRACE_PURGED", "intermediate files removed")
    if inv["launch_state"] != "started":
        raise err(409, "TRACE_NOT_STARTED", "launch not confirmed")
    if part == "output" and inv["state"] != "succeeded":
        raise err(409, "TRACE_NO_OUTPUT", "no successful response")
    if part == "prompt":
        try:
            text = _read(engine.runs, did, "calls", iid, "prompt.txt").decode()
            obj = json.loads(text)
            if isinstance(obj, dict) and obj.get("purpose") == inv["purpose"]:
                return {"source": "prompt", "text": text}
        except (OSError, ValueError, RecursionError):
            pass
    else:
        # Reuse the protocol parser only. No process, credential preparation or tool execution.
        if adapter and not purged:
            try:
                raw = _read(engine.runs, did, "calls", iid, "stdout.bin")
                # Parsed the way it was when the call ended: a read-tier reply holds tool events
                # that a text-only reading would call a violation.
                result = _call_parse(adapter, raw, inv["exit_code"], engine.runs / did / "calls" / iid, access)
                if result.get("ok") and isinstance(result.get("text"), str) and result["text"]:
                    return {"source": "reply", "text": result["text"]}
            except (OSError, ValueError, TypeError, AttributeError, RecursionError):
                pass
        # A removed CLI or unavailable capture can still have an intact published artifact.
        if art and art["id"].isalnum():
            try:
                data = _read(engine.runs, did, "artifacts", art["id"] + ".txt")
                if hashlib.sha256(data).hexdigest() == art["sha256"]:
                    return {"source": art["kind"], "text": data.decode()}
            except (OSError, ValueError):
                pass
    raise err(404, "TRACE_UNAVAILABLE", "no readable record")
