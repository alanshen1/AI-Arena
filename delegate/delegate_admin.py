"""Recheck of unknown exits, clone prefill and deletion (spec §8.4, §9).

Functions take the Engine; they add no state of their own.
"""
import json
import secrets
import shutil
from pathlib import Path

from . import delegate_policy as policy
from .arena_delegate import TERMINAL, err
from .delegate_runner import exit_evidence


# ---------------------------------------------------------------- D/recheck
def recheck(engine, actor, did, body):
    """Clear one ``unknown`` call, on machine evidence only. Without enough
    evidence the call stays isolated and keeps its slot and concurrency."""
    def run():
        c = engine.conn
        row = engine._row(did)
        inv = c.execute("SELECT * FROM delegate_invocations WHERE delegation_id=? AND id=?",
                        (did, body.get("invocation_id"))).fetchone()
        if inv is None:
            raise err(404, "NOT_FOUND", "no such invocation")
        if inv["state"] != "unknown" or body.get("epoch") != inv["epoch"]:
            raise err(409, "STATE_NOT_ALLOWED", "this call is not waiting for a recheck")
        call_dir = Path(row["run_dir"]) / "calls" / inv["id"]
        held = engine.unknown.get(inv["id"])
        if held:
            held.proc.poll()                # reap our own child so a dead process is not seen as alive
        evidence = exit_evidence(call_dir, json.loads(inv["process_identity_json"] or "{}"),
                                 allow_missing_lock=(inv["launch_state"] == "uncertain"))
        if not evidence["ok"]:
            return 200, {"cleared": False, "evidence": evidence, "invocation_id": inv["id"]}, did, []
        cleaning = row["status"] in ("canceling", "stopping", "draining")
        state = "canceled" if row["status"] == "canceling" else "interrupted" if cleaning else "failed"
        # launch_state is kept: clearing never rewrites what was charged
        c.execute("UPDATE delegate_invocations SET state=?, clearance_json=?, ended_at=?, error_json=? "
                  "WHERE id=?", (state, json.dumps(evidence), engine.clock(),
                                 json.dumps({"code": "exit_unknown_cleared"}), inv["id"]))
        engine.unknown.pop(inv["id"], None)
        adapter = engine.adapters.get(inv["tool"])
        engine._event(did, "invocation", {"id": inv["id"], "state": state, "cleared": True})
        if not cleaning and row["status"] not in TERMINAL:
            engine._call_failed(row, inv, "exit_unknown")
        spawn = list(engine._after_call(did) or [])
        if adapter:
            spawn.append(lambda a=adapter, d=call_dir: a.cleanup(d))    # cleanup outside DB tx (N-01)
        return 200, {"cleared": True, "evidence": evidence, "snapshot": engine.snapshot(did)}, did, spawn
    return engine.command(actor, body.pop("_key", None), "recheck", did, body, run)


# ---------------------------------------------------------------- D/clone
def clone(engine, did):
    """Prefill only. Nothing is written and no authorization or budget carries over."""
    with engine.lock:
        row = engine._row(did)
        scope = json.loads(row["scope_json"])
        plan = engine.conn.execute(
            "SELECT body_json FROM delegate_plans WHERE delegation_id=? ORDER BY version DESC LIMIT 1",
            (did,)).fetchone()
        tasks = json.loads(plan["body_json"])["tasks"] if plan else []
        return {"source_id": did, "goal": row["goal"], "success_criteria": scope.get("success_criteria", ""),
                "cwd": row["cwd"], "roles": json.loads(row["roles_json"]), "pattern": row["pattern"],
                "pattern_params": json.loads(row["pattern_params_json"]) if row["pattern_params_json"] else None,
                "read_mode": scope.get("read_mode", "copy"),
                "allow_repair": scope.get("allow_repair", False),
                "allow_questions": scope.get("allow_questions", True), "task_draft": tasks,
                "note": "run preflight again; the old digest, authorization and budget do not carry over"}


# ---------------------------------------------------------------- D/delete
def _targets(engine, row, mode):
    """Relative paths under this delegation's run directory, and artifact ids to purge."""
    did = row["id"]
    run_dir = Path(row["run_dir"])
    keep = row["final_artifact_id"]
    arts = engine.conn.execute(
        "SELECT id, relative_path, bytes, state FROM delegate_artifacts WHERE delegation_id=? "
        "AND purged_at IS NULL", (did,)).fetchall()
    if mode == "delete_all":
        paths = ["."]
        ids = [a["id"] for a in arts]
    else:
        paths = [p for p in ("view", "calls", "progress") if (run_dir / p).exists()]
        ids = [a["id"] for a in arts if a["id"] != keep]
        paths += [a["relative_path"] for a in arts
                  if a["id"] != keep and not a["relative_path"].startswith("progress/")]
    size = 0
    for p in paths:
        target = run_dir / p
        if target.is_dir():
            size += sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
        elif target.exists():
            size += target.stat().st_size
    return {"mode": mode, "paths": sorted(paths), "artifact_ids": sorted(ids), "bytes": size}


def _check_deletable(row, mode):
    if mode not in ("purge_files", "delete_all"):
        raise policy.invalid("mode must be purge_files or delete_all", field="mode")
    if row["status"] not in TERMINAL:
        raise err(409, "STATE_NOT_ALLOWED", "only a finished delegation can be deleted")
    if mode == "purge_files" and row["status"] == "failed" and row["phase"] == "synthesis":
        raise err(409, "STATE_NOT_ALLOWED", "a failed synthesis still needs its inputs for a retry")


def delete_preview(engine, did, mode="purge_files"):
    with engine.lock:
        row = engine._row(did)
        _check_deletable(row, mode)
        targets = _targets(engine, row, mode)
        return dict(targets, delete_digest=policy.digest(targets))


def delete(engine, actor, did, body):
    key = body.pop("_key", None)
    mode = body.get("mode", "purge_files")

    def run():
        c = engine.conn
        row = engine._row(did)
        _check_deletable(row, mode)
        targets = _targets(engine, row, mode)
        if body.get("delete_digest") != policy.digest(targets):
            raise err(409, "REVISION_CONFLICT", "contents changed; preview again")
        runs_root = engine.runs.resolve()
        rel_run = str(Path(row["run_dir"]).resolve().relative_to(runs_root))
        dele = "X" + did[1:] + ("a" if mode == "delete_all" else "p") + secrets.token_hex(4)
        c.execute(
            "INSERT INTO delegate_deletions(id,delegation_id,actor,request_key,mode,targets_json,state,"
            "created_at) VALUES(?,?,?,?,?,?,'pending_files',?)",
            (dele, did, actor, key, mode, json.dumps(dict(targets, run_dir=rel_run)), engine.clock()))
        if mode == "delete_all":
            # reverse dependency order; deferred keys are checked at commit. The P2 tables come
            # first: they refer to plans, tasks, attempts, calls and events, and exist only in
            # a database a P2 service has opened.
            present = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ("delegate_proposals", "delegate_coordination", "delegate_edge_waivers"):
                if table in present:
                    c.execute("DELETE FROM %s WHERE delegation_id=?" % table, (did,))
            for table in ("delegate_artifacts", "delegate_invocations", "delegate_attempts",
                          "delegate_tasks", "delegate_events", "delegate_plans"):
                c.execute("DELETE FROM %s WHERE delegation_id=?" % table, (did,))
            c.execute("DELETE FROM delegations WHERE id=?", (did,))
        else:
            for aid in targets["artifact_ids"]:
                # a log still open belongs to a call whose exit is unconfirmed: it cannot be purged yet
                c.execute("UPDATE delegate_artifacts SET purged_at=? WHERE delegation_id=? AND id=? "
                          "AND state!='streaming'", (engine.clock(), did, aid))
        return 202, {"deletion_id": dele, "state": "pending_files", "mode": mode,
                     "bytes": targets["bytes"]}, None if mode == "delete_all" else did, []
    status, out = engine.command(actor, key, "delete", did, body, run)
    if status == 202:
        finish_deletions(engine)                # a replay with the same key then reports the final state
    return status, out


def finish_deletions(engine):
    """Remove files of every registered deletion. Safe to repeat: a missing
    target counts as done. Also run at startup before business requests."""
    with engine.lock:
        pending = engine.conn.execute(
            "SELECT * FROM delegate_deletions WHERE state='pending_files'").fetchall()
    runs_root = engine.runs.resolve()
    done = 0
    for d in pending:
        targets = json.loads(d["targets_json"])
        did = d["delegation_id"]
        error = None
        try:
            raw_expected = runs_root / did
            if raw_expected.is_symlink():
                raise ValueError("delegation directory is a symlink")
            expected_dir = raw_expected.resolve()
            if expected_dir.parent != runs_root:
                raise ValueError("delegation directory escapes runs root")
            raw_run = targets.get("run_dir", did)
            run_path = Path(raw_run)
            if not run_path.is_absolute() and (runs_root / run_path).is_symlink():
                raise ValueError("run_dir is a symlink")
            resolved_run = (run_path if run_path.is_absolute() else runs_root / run_path).resolve()
            if resolved_run != expected_dir:
                raise ValueError("run_dir does not match delegation directory")
            for rel in targets["paths"]:
                rel_path = Path(rel)
                if rel_path.is_absolute() or ".." in rel_path.parts:
                    raise ValueError("unsafe deletion path: %s" % rel)
                if rel == ".":
                    if d["mode"] != "delete_all":
                        raise ValueError("cannot delete delegation root in purge_files mode")
                    target = expected_dir
                else:
                    raw_target = expected_dir / rel_path
                    if raw_target.is_symlink():
                        raw_target.parent.resolve().relative_to(expected_dir)
                        raw_target.unlink()
                        continue
                    target = raw_target.resolve()
                    target.relative_to(expected_dir)
                    if target == expected_dir or target == runs_root:
                        raise ValueError("refusing to delete directory root")
                if target.is_dir():
                    shutil.rmtree(target)
                elif target.exists() or target.is_symlink():
                    target.unlink()
        except (OSError, ValueError) as exc:
            error = {"code": "DELETE_FAILED", "message": str(exc)[:200]}
        with engine.tx() as c:
            if error:                                           # keep the registration; never report 200
                c.execute("UPDATE delegate_deletions SET error_json=? WHERE id=?", (json.dumps(error), d["id"]))
                continue
            c.execute("UPDATE delegate_deletions SET state='done', finished_at=?, error_json=NULL WHERE id=?",
                      (engine.clock(), d["id"]))
            c.execute("UPDATE delegate_commands SET status_code=200, response_json=? WHERE actor=? AND request_key=?",
                      (json.dumps({"deletion_id": d["id"], "state": "done", "mode": d["mode"]}),
                       d["actor"], d["request_key"]))
            done += 1
    return done
