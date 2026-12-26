"""Arena: Delegate's execution and authorization layer (spec §5, §7, §8.4).

Owns dispatch, budget, state commits and gates. Models only propose. Every
state change, its event, idempotency receipt and ``last_seq`` commit in one
transaction, and no database transaction is held while an external process runs.
"""
import base64
import hashlib
import inspect
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import PHASE
from . import delegate_policy as policy
from . import delegate_prompts as prompts
from . import delegate_workspace as workspace
from .delegate_policy import PolicyError
from .delegate_runner import (Launch, PromptTooLarge, classify_rejection, exit_evidence, host_boot_id,
                              make_call_dir, prepare_call_dir)
from .delegate_store import StoreError

ACTIVE = ("starting", "running", "collecting", "unknown")
TERMINAL = ("done", "failed", "canceled")
HALTED = ("canceling", "stopping", "draining", "interrupted", *TERMINAL)
USABLE = ("passed", "not_reviewed")
REBINDABLE = ("Subagents", "Coordinator", "Synthesizer")   # the plan is already made, so not Orchestrator
PREFLIGHT_TTL = 10 * 60
DETAIL_BUDGET = 16 * 1024          # least UTF-8 bytes of unresolved + evidence handed on per upstream result
DETAIL_POOL = 256 * 1024           # shared by all results one consumer receives (v5.6 M56-002)


def detail_budget(n):
    """Per-result share when a consumer receives ``n`` results: the pool split
    evenly, never below DETAIL_BUDGET."""
    return max(DETAIL_BUDGET, DETAIL_POOL // max(n, 1))
MAX_ACTIVE = 4

# ---------------------------------------------------------------- legal state changes
# Every change of a delegation's status, a task's status or a call's state that the
# engine is meant to make. A state that is missing as a key, or maps to nothing, has no
# way out. The tables are checked where the value is written, in the database, so a
# write from any module and any SQL statement is covered (see Engine._guard_transitions).
# Adding a path to the code means adding its edge here, with the reason.
DELEGATION_MOVES = {
    "planning": ("awaiting_approval",       # a valid plan arrived
                 "failed",                  # planning failed, or its repair cannot be paid for
                 "needs_attention",         # the Orchestrator's tool lost its capability
                 "stopping", "interrupted", # interrupt; restart with nothing in flight
                 "canceling"),
    "awaiting_approval": ("running", "canceling"),
    "running": ("needs_attention", "synthesizing", "stopping", "interrupted", "draining", "canceling"),
    "needs_attention": ("running", "planning", "awaiting_approval", "synthesizing",   # resume, retry, budget, rebind
                        "draining", "failed", "canceling"),
    "synthesizing": ("done", "failed", "needs_attention", "stopping", "interrupted", "canceling"),
    "stopping": ("interrupted", "canceling"),
    "interrupted": ("running", "planning", "awaiting_approval", "synthesizing", "draining", "canceling"),
    "draining": ("synthesizing", "failed", "canceling"),
    "canceling": ("canceled",),
    "failed": ("synthesizing",),            # retry of a failed synthesis only
    "done": (), "canceled": (), "reconciliation_required": (),
}
TASK_MOVES = {
    "pending": ("running", "blocked", "skipped", "canceled"),
    "blocked": ("pending", "skipped", "canceled"),
    "running": ("done", "failed",
                "pending",                  # its call never started, was stopped, or a restart took it back
                "skipped", "canceled"),
    "failed": ("pending",),                 # retry
    "done": (), "skipped": (), "canceled": (),
    "awaiting_review": ("canceled",), "reviewing": ("canceled",), "redo": ("canceled",),      # P2 states
}
CALL_MOVES = {
    "reserved": (),
    "starting": ("running",
                 "canceled",                # released before it started
                 "unknown", "interrupted"), # the launch could not be confirmed either way
    "running": ("succeeded", "failed", "canceled", "interrupted", "unknown"),
    "collecting": (),
    "unknown": ("failed", "canceled", "interrupted"),   # cleared on machine evidence
    "succeeded": (), "failed": (), "canceled": (), "interrupted": (),
}
TRANSITION_TABLES = (("delegation", "delegations", "status", DELEGATION_MOVES),
                     ("task", "delegate_tasks", "status", TASK_MOVES),
                     ("call", "delegate_invocations", "state", CALL_MOVES))
EXIT_EVIDENCE_GRACE = 1.0       # seconds a finished call's exit evidence may take to settle


TITLE_MAX = 80
_BARE_PATH = re.compile(r"^(~|/|[A-Za-z]:\\|https?://|file://)\S*$")


def derive_title(goal):
    """Short display name for a goal: its first sentence, skipping leading lines
    that are only a path or a link (people often paste the folder first)."""
    parts = [p.strip() for p in re.split(r"[。\n]", goal or "") if p.strip()]
    text = next((p for p in parts if not _BARE_PATH.match(p)), parts[0] if parts else "")
    return text if len(text) <= TITLE_MAX else text[:TITLE_MAX - 1] + "…"


_GOAL_PATH = re.compile(r"(?<![A-Za-z0-9._~/-])(~?/[^\s]+)")
_PATH_STOP = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")
_PATH_TAIL = "，。；、：:;,.)）》」\"'"
GOAL_PATHS_MAX = 5


def goal_paths_outside(goal, cwd):
    """Local paths named in the goal that exist on this machine but lie outside
    the working directory. The goal travels as text only, so no executor can
    read them (v5.4 M54-001). Advisory: a stat per candidate, never a read."""
    try:
        root = Path(cwd).expanduser().resolve()
    except (OSError, RuntimeError, ValueError, TypeError):
        return []
    found = []
    for token in _GOAL_PATH.findall(goal or ""):
        # as typed, then cut where CJK text or punctuation runs straight on after the path
        for cand in (token.rstrip(_PATH_TAIL), _PATH_STOP.split(token)[0].rstrip(_PATH_TAIL)):
            try:
                path = Path(cand).expanduser()
                if not path.is_absolute() or not path.exists():
                    continue
                path = path.resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if path != root and root not in path.parents and path not in root.parents and cand not in found:
                found.append(cand)
            break
    return found[:GOAL_PATHS_MAX]


def display_title(goal, scope_json):
    custom = (json.loads(scope_json) if scope_json else {}).get("title")
    return custom or derive_title(goal)


def err(status, code, message, **details):
    return PolicyError(code, message, status=status, details=details)


def _contains_secret(blobs, markers):
    """Detect raw, whitespace-stripped (cross-line), or base64-encoded secret echo (D27, N-10)."""
    if not markers:
        return False
    checks = []
    for m in markers:
        if not isinstance(m, str) or len(m) < 12:
            continue
        checks.append(m)
        b64 = base64.b64encode(m.encode("utf-8")).decode("ascii").rstrip("=")
        if len(b64) >= 16:
            checks.append(b64)
    if not checks:
        return False
    for blob in blobs:
        if not blob:
            continue
        if any(c in blob for c in checks):
            return True
        compact = re.sub(r"\s+", "", blob)
        if any(c in compact for c in checks):
            return True
    return False


def _scrub_call_io(call_dir):
    """Remove raw stdout/stderr capture files when credential echo is detected (D27, R-04)."""
    for name in ("stdout.bin", "stderr.bin"):
        p = Path(call_dir) / name
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def _call_parse(adapter, raw_stdout, code, call_dir, access="text_only"):
    """Invoke adapter.parse without swallowing internal TypeErrors (R-03). An
    adapter that knows the read tier is told which tier this call ran in."""
    sig = inspect.signature(adapter.parse)
    var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    kwargs = {}
    if "call_dir" in sig.parameters or var_kw:
        kwargs["call_dir"] = call_dir
    if "tools" in sig.parameters:
        kwargs["tools"] = access == "read_files"
    return adapter.parse(raw_stdout, code, **kwargs)


def _cleanup_call(adapter, call_dir):
    """Projected credentials and the per-call material copy do not outlive the call."""
    adapter.cleanup(call_dir)
    shutil.rmtree(Path(call_dir) / "material", ignore_errors=True)


class Engine:
    def __init__(self, store, runs_root, adapters, boot_id, *, call_timeout=600, clock=time.time):
        self.conn = store.conn
        self.runs = Path(runs_root)
        self.adapters = adapters            # tool -> Adapter
        self.boot_id = boot_id
        self.call_timeout = call_timeout
        self.clock = clock
        self.lock = threading.RLock()
        self._tx_depth = 0
        self._after_commit = []             # callables run once the outermost transaction has committed
        self.preflights = {}
        self.launches = {}                  # invocation id -> Launch
        self.threads = []
        self.closed = False
        self.unknown = {}                   # invocation id -> Launch whose exit is unconfirmed
        self.stale_caps = set()             # runtime-revoked (tool, access, model) tuples
        self._fps = {}                      # tool -> fingerprint as of the last refresh
        self._fp_lock = threading.Lock()    # serializes refreshes; never taken under self.lock
        self.illegal_transitions = []       # (kind, id, from, to) seen in "record" mode
        self.runs.mkdir(parents=True, exist_ok=True)
        self._guard_transitions(os.environ.get("DELEGATE_TRANSITIONS", "record"))

    def _guard_transitions(self, mode):
        """Hold every status write to TRANSITION_TABLES with triggers on this connection.
        They are TEMP triggers: nothing is added to the database file or its schema, and
        they see every UPDATE whatever code issued it.

        ``record`` (the default) lets an unlisted change through, notes it in
        ``illegal_transitions`` and on stderr: a path the tables do not know yet must not
        take a running service down. ``enforce`` refuses the statement, which rolls its
        transaction back; the test suite runs this way. ``off`` installs nothing."""
        self.transition_mode = mode
        if mode not in ("record", "enforce"):
            return
        c = self.conn
        c.execute("CREATE TEMP TABLE IF NOT EXISTS delegate_transition_log(kind TEXT, id TEXT, was TEXT, now TEXT)")
        for kind, table, column, moves in TRANSITION_TABLES:
            key = "id" if kind != "task" else "delegation_id || '/' || OLD.id"
            if mode == "record":
                legal = " OR ".join("(OLD.{0}='{1}' AND NEW.{0} IN ({2}))".format(
                    column, was, ",".join("'%s'" % n for n in now)) for was, now in moves.items() if now)
                c.execute("DROP TRIGGER IF EXISTS temp.delegate_guard_%s" % kind)
                c.execute("CREATE TEMP TRIGGER delegate_guard_{kind} BEFORE UPDATE OF {col} ON main.{table} "
                          "WHEN OLD.{col} <> NEW.{col} AND NOT ({legal}) BEGIN "
                          "INSERT INTO delegate_transition_log VALUES('{kind}', OLD.{key}, OLD.{col}, NEW.{col}); END"
                          .format(kind=kind, col=column, table=table, legal=legal,
                                  key=key if kind == "task" else "id"))
                continue
            # SQLite before 3.47 takes only a literal in RAISE, so each refused pair gets its
            # own trigger and the message can name both ends.
            states = sorted(moves)
            for was in states:
                for now in states:
                    if now == was or now in moves[was]:
                        continue
                    name = "delegate_guard_%s_%s_%s" % (kind, was, now)
                    c.execute("DROP TRIGGER IF EXISTS temp.%s" % name)
                    c.execute("CREATE TEMP TRIGGER {name} BEFORE UPDATE OF {col} ON main.{table} "
                              "WHEN OLD.{col}='{was}' AND NEW.{col}='{now}' BEGIN "
                              "SELECT RAISE(ABORT, 'illegal {kind} transition: {was} -> {now}'); END"
                              .format(name=name, col=column, table=table, kind=kind, was=was, now=now))

    def _note_illegal_transitions(self):
        """After a commit in ``record`` mode: report what the tables did not allow."""
        rows = self.conn.execute("SELECT kind, id, was, now FROM delegate_transition_log").fetchall()
        if not rows:
            return
        self.conn.execute("DELETE FROM delegate_transition_log")
        for r in rows:
            self.illegal_transitions.append(tuple(r))
            sys.stderr.write("[%s] unlisted %s transition on %s: %s -> %s\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S"), r["kind"], r["id"], r["was"], r["now"]))
        sys.stderr.flush()

    # ------------------------------------------------------------ helpers
    @contextmanager
    def tx(self):
        """One transaction per outermost block; inner blocks are savepoints.
        Whatever fails, body or COMMIT, the connection is left with no open
        transaction, so the next caller can begin one (§8.4)."""
        with self.lock:
            if self._tx_depth == 0:
                self.conn.execute("BEGIN IMMEDIATE")
                self._tx_depth = 1
                self._after_commit = []
                try:
                    yield self.conn
                except BaseException:
                    self._tx_depth = 0
                    self._after_commit = []
                    if self.conn.in_transaction:        # SQLite ends it itself on some errors (disk full, I/O)
                        self.conn.execute("ROLLBACK")
                    raise
                self._tx_depth = 0
                done, self._after_commit = self._after_commit, []
                try:
                    self.conn.execute("COMMIT")
                except BaseException:
                    # A COMMIT refused by a deferred foreign key or a busy database leaves the
                    # transaction open. Without this the next BEGIN IMMEDIATE fails until restart.
                    if self.conn.in_transaction:
                        self.conn.execute("ROLLBACK")
                    raise
                if self.transition_mode == "record":
                    self._note_illegal_transitions()
                for fn in done:
                    fn()
            else:
                sp = "sp_%d" % self._tx_depth
                self._tx_depth += 1
                mark = len(self._after_commit)
                self.conn.execute("SAVEPOINT " + sp)
                try:
                    yield self.conn
                except BaseException:
                    self._tx_depth -= 1
                    del self._after_commit[mark:]
                    self.conn.execute("ROLLBACK TO " + sp)
                    self.conn.execute("RELEASE " + sp)
                    raise
                self._tx_depth -= 1
                self.conn.execute("RELEASE " + sp)

    def _on_commit(self, fn):
        """Run ``fn`` once the current transaction has really committed; never if it
        rolls back. For in-memory and file-system effects that must not get ahead of
        the database."""
        if self._tx_depth == 0:
            fn()
        else:
            self._after_commit.append(fn)

    def _row(self, did):
        row = self.conn.execute("SELECT * FROM delegations WHERE id=?", (did,)).fetchone()
        if row is None:
            raise err(404, "NOT_FOUND", "no such delegation")
        return row

    def _event(self, did, kind, payload):
        row = self.conn.execute("SELECT last_seq, epoch FROM delegations WHERE id=?", (did,)).fetchone()
        seq = row["last_seq"] + 1
        self.conn.execute("UPDATE delegations SET last_seq=?, updated_at=? WHERE id=?",
                          (seq, self.clock(), did))
        self.conn.execute(
            "INSERT INTO delegate_events(delegation_id,seq,epoch,kind,payload_json,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (did, seq, row["epoch"], kind, json.dumps(payload, ensure_ascii=False), self.clock()))

    def _set_status(self, did, status, *, phase=None, bump=True, **extra):
        sets, args = ["status=?"], [status]
        if phase:
            sets.append("phase=?"); args.append(phase)
        for key, value in extra.items():
            sets.append(key + "=?"); args.append(value)
        if bump:
            sets.append("revision=revision+1")
        self.conn.execute("UPDATE delegations SET %s WHERE id=?" % ",".join(sets), (*args, did))
        row = self._row(did)
        self._event(did, "phase", {"status": status, "phase": row["phase"], "revision": row["revision"],
                                   "epoch": row["epoch"], "intent": row["intent"],
                                   "reason": row["reason"],
                                   "error": json.loads(row["error_json"]) if row["error_json"] else None})

    def _active_count(self, did=None):
        sql = "SELECT COUNT(*) FROM delegate_invocations WHERE state IN (%s)" % ",".join("?" * len(ACTIVE))
        args = list(ACTIVE)
        if did:
            sql += " AND delegation_id=?"; args.append(did)
            return self.conn.execute(sql, args).fetchone()[0]
        probes = self.conn.execute("SELECT COUNT(*) FROM delegate_probes WHERE state IN "
                                   "('starting','running','collecting','unknown')").fetchone()[0]
        return self.conn.execute(sql, args).fetchone()[0] + probes     # probes share the global limit

    # ------------------------------------------------------------ capability gate
    def refresh_fingerprints(self, tools=None):
        """Call OUTSIDE the engine lock, before a pass that checks capabilities.
        A fingerprint is cheap while the tool's binary and credential file are
        unchanged; when either changed it means running ``--version`` and hashing
        the binary, which can take seconds. Done under the engine lock that stalls
        every request. One refresh also gives a whole pass one consistent answer."""
        with self._fp_lock:
            for tool, adapter in list(self.adapters.items()):
                if tools is None or tool in tools:
                    self._fps[tool] = adapter.fingerprint()

    def _fingerprint(self, adapter):
        fp = self._fps.get(adapter.tool)
        if fp is None:                      # never refreshed: first use
            fp = self._fps[adapter.tool] = adapter.fingerprint()
        return fp

    def unmet_capabilities(self, snapshot, review_mode="off", read_mode="copy"):
        """Roles this delegation would call (§6.2): Orchestrator, Synthesizer and
        every slot; Coordinator only when the review policy is not off."""
        need = {r["role"]: r for r in policy.verification_requirements(snapshot)}
        unmet = []
        for path, role in policy.iter_roles(snapshot):
            if path == "Coordinator" and review_mode == "off":
                continue
            adapter = self.adapters.get(role["tool"])
            access = "read_files" if path.startswith("Subagents") and read_mode == "copy" else "text_only"
            if adapter is None or not self.has_access(adapter, access, role["model"]):
                unmet.append({"role": path, "tool": role["tool"], "reason": "capability_unverified",
                              "access": access})
            elif need[path]["required"] and not adapter.model_evidence:
                unmet.append({"role": path, "tool": role["tool"], "reason": "model_evidence_missing"})
        return unmet

    def has_access(self, adapter, access, model):
        """Verified by the adapter's bundled admission, or by a probe record whose
        tool version, configuration and model scope all still match (N-07 persisted stale)."""
        if (adapter.tool, access, model) in self.stale_caps:
            return False
        fp = self._fingerprint(adapter)
        mhash = policy.digest({"model": model})
        with self.lock:
            stale_row = self.conn.execute(
                "SELECT 1 FROM delegate_capabilities WHERE tool=? AND version=? AND exe_fingerprint=? AND "
                "flags_hash=? AND config_fingerprint=? AND access=? AND model_scope_hash=? AND state='stale'",
                (adapter.tool, fp["version"], fp["exe_fingerprint"], fp["flags_hash"], fp["config_fingerprint"],
                 access, mhash)).fetchone()
            if stale_row is not None:
                return False
            if access in adapter.verified:
                return True
            if not adapter.probe_access:
                return False
            row = self.conn.execute(
                "SELECT 1 FROM delegate_capabilities WHERE tool=? AND version=? AND exe_fingerprint=? AND "
                "flags_hash=? AND config_fingerprint=? AND access=? AND model_scope_hash=? AND state='verified'",
                (adapter.tool, fp["version"], fp["exe_fingerprint"], fp["flags_hash"], fp["config_fingerprint"],
                 access, mhash)).fetchone()
        return row is not None

    def mark_capability_stale(self, tool, access, model):
        """Revoke capability for (tool, access, model) persistently until re-verified (§3.3, §6.2, N-07)."""
        self.stale_caps.add((tool, access, model))
        adapter = self.adapters.get(tool)
        fp = self._fingerprint(adapter) if adapter else None
        mhash = policy.digest({"model": model})
        with self.lock:
            self.conn.execute(
                "UPDATE delegate_capabilities SET state='stale' WHERE tool=? AND access=? "
                "AND model_scope_hash=? AND state='verified'",
                (tool, access, mhash))
            if fp is not None:
                self.conn.execute(
                    "INSERT OR REPLACE INTO delegate_capabilities(tool,version,exe_fingerprint,flags_hash,"
                    "config_fingerprint,access,model_scope_hash,method,state,verified_at,evidence_ref) "
                    "VALUES(?,?,?,?,?,?,?,'local_check','stale',?,NULL)",
                    (tool, fp["version"], fp["exe_fingerprint"], fp["flags_hash"], fp["config_fingerprint"],
                     access, mhash, self.clock()))

    def clear_stale_capability(self, tool, access, model):
        self.stale_caps.discard((tool, access, model))

    def _role_access(self, scope, role):
        return "read_files" if role == "Subagents" and scope.get("read_mode", "copy") == "copy" else "text_only"

    def _task_access(self, scope, role, task_spec=None):
        """What one call really gets: the role's tier, narrowed by what its task asked
        for. A task that declared only ``text_only`` receives extracted text even when
        the delegation hands out read-only copies; it never gets a file tool it did
        not ask for (D33). The capability a slot must hold is still the role's tier."""
        access = self._role_access(scope, role)
        if access == "read_files" and task_spec is not None and "read_files" not in (
                task_spec.get("requested_access") or ["read_files"]):
            return "text_only"
        return access

    def _role_path(self, snapshot, role, slot_id=None):
        if role == "Subagents":
            for i, s in enumerate(snapshot["Subagents"]):
                if s["slot_id"] == slot_id:
                    return "Subagents[%d]" % i
        return role

    def _role_capability_ok(self, scope, snapshot, role, slot_id=None):
        cfg = self._role_for(snapshot, role, slot_id)
        adapter = self.adapters.get(cfg["tool"])
        access = self._role_access(scope, role)
        if adapter is None or not self.has_access(adapter, access, cfg["model"]):
            return False
        need = {r["role"]: r for r in policy.verification_requirements(snapshot)}
        path = self._role_path(snapshot, role, slot_id)
        if need[path]["required"] and not adapter.model_evidence:
            return False
        return True

    # ------------------------------------------------------------ preflight
    def preflight(self, actor, body, saved_roles, data_root):
        self.refresh_fingerprints()
        goal = body.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            raise policy.invalid("goal is required", field="goal")
        criteria = body.get("success_criteria", "")
        if not isinstance(criteria, str):
            raise policy.invalid("success_criteria must be a string", field="success_criteria")
        snapshot = policy.normalize_roles(body.get("roles") or saved_roles)
        review_mode = body.get("review_mode", "off")
        if review_mode not in policy.REVIEW_MODES:
            raise policy.invalid("unknown review policy", field="review_mode")
        read_mode = body.get("read_mode", "copy")
        if read_mode not in ("copy", "text"):
            raise policy.invalid("read_mode must be copy or text", field="read_mode")
        repair = body.get("allow_repair", False)
        if not isinstance(repair, bool):
            raise policy.invalid("allow_repair must be a boolean", field="allow_repair")
        call_limit, scarce_limit = body.get("call_limit"), body.get("scarce_limit", 0)
        policy.validate_limits(call_limit, scarce_limit, snapshot)
        pattern, params, unmet = policy.normalize_pattern(body.get("pattern"), body.get("pattern_params"),
                                                          snapshot, PHASE)
        unmet = [{"reason": u} for u in unmet]
        if PHASE == "P1" and review_mode != "off":
            unmet.append({"reason": "review_needs_p2"})
        unmet += self.unmet_capabilities(snapshot, review_mode, read_mode)
        scan = workspace.scan(body.get("cwd", ""), data_root)
        minimum = policy.known_minimum_calls(pattern, params)
        total_bytes = scan["groups"][0]["bytes"] if scan["groups"] else 0
        text_truncated = read_mode == "text" and total_bytes > workspace.TEXT_BUDGET
        materials_empty = not scan["manifest"]["files"]
        outside = goal_paths_outside(goal, scan["manifest"]["root"])
        payload = {
            "goal": goal.strip(), "success_criteria": criteria, "roles": snapshot,
            "review_mode": review_mode, "read_mode": read_mode, "allow_repair": repair, "pattern": pattern,
            "pattern_params": params, "call_limit": call_limit, "scarce_limit": scarce_limit,
            "manifest": scan["manifest"], "groups": scan["groups"], "rules_version": 1,
            "goal_paths_outside": outside,
        }
        pid = "P" + secrets.token_hex(8)
        record = {"id": pid, "actor": actor, "payload": payload, "digest": policy.digest(payload),
                  "expires": self.clock() + PREFLIGHT_TTL, "unmet": unmet}
        with self.lock:
            now = self.clock()
            for key in [k for k, v in self.preflights.items() if v["expires"] <= now]:
                del self.preflights[key]
            self.preflights[pid] = record
        orch, synth = snapshot["Orchestrator"], snapshot["Synthesizer"]
        return {
            "preflight_id": pid, "preflight_digest": record["digest"], "expires_in": PREFLIGHT_TTL,
            "groups": scan["groups"], "excluded": scan["excluded"][:200],
            "excluded_total": len(scan["excluded"]), "roles": snapshot,
            "pattern": pattern, "pattern_params": params, "review_mode": review_mode, "read_mode": read_mode,
            "text_budget_bytes": workspace.TEXT_BUDGET if read_mode == "text" else None,
            "text_truncated": text_truncated,
            "materials_empty": materials_empty, "goal_paths_outside": outside,
            "call_limit": call_limit, "scarce_limit": scarce_limit,
            "scarce": policy.scarce_minimum(snapshot, 1 if repair else 0),
            "known_minimum_calls": minimum,
            "call_limit_low": minimum is not None and call_limit < minimum,
            "verification": policy.verification_requirements(snapshot), "unmet": unmet,
            "flows": [
                {"recipient": "Orchestrator", "tool": orch["tool"], "model": orch["model"],
                 "forms": ["goal", "directory_listing"], "purpose": "plan"},
                *[{"recipient": s["label"], "tool": s["tool"], "model": s["model"],
                   "forms": ["read_only_view" if read_mode == "copy" else "file_text"], "purpose": "execute"}
                  for s in snapshot["Subagents"]],
                {"recipient": "Synthesizer", "tool": synth["tool"], "model": synth["model"],
                 "forms": ["released_summaries", "released_evidence"], "purpose": "synthesize"}],
        }

    # ------------------------------------------------------------ idempotent commands
    def command(self, actor, key, action, did, body, fn):
        """Replay by Idempotency-Key first, then run. State changes and receipt
        commit in ONE transaction; spawns happen strictly after COMMIT (§8.4)."""
        if not key:
            raise err(400, "BAD_REQUEST", "Idempotency-Key header is required")
        request_hash = hashlib.sha256(policy.canonical_json(
            {"action": action, "id": did, "body": body}).encode()).hexdigest()
        spawns = []
        self.refresh_fingerprints()
        with self.tx():
            if self.closed:
                # Stopping or restarting. Accepting now would start a call only to kill it,
                # after it was charged. Nothing is stored, so the same key can be sent again.
                raise err(503, "NOT_READY", "service is stopping")
            row = self.conn.execute(
                "SELECT request_hash,status_code,response_json FROM delegate_commands "
                "WHERE actor=? AND request_key=?", (actor, key)).fetchone()
            if row:
                if row["request_hash"] != request_hash:
                    raise err(409, "IDEMPOTENCY_CONFLICT", "key was used with different content")
                return row["status_code"], json.loads(row["response_json"])
            result = fn()
            if len(result) == 4:
                status, response, target, spawns = result
            else:
                status, response, target = result
                spawns = []
            self.conn.execute(
                "INSERT INTO delegate_commands(actor,request_key,request_hash,delegation_id,action,"
                "expected_revision,status_code,response_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (actor, key, request_hash, target, action, body.get("expected_revision"), status,
                 json.dumps(response, ensure_ascii=False), self.clock()))
        self._spawn_all(spawns)
        self.tick_all()
        return status, response

    def _check_revision(self, row, body):
        expected = body.get("expected_revision")
        if isinstance(expected, bool) or not isinstance(expected, int):
            raise err(400, "BAD_REQUEST", "expected_revision is required")
        if expected != row["revision"]:
            raise err(409, "REVISION_CONFLICT", "delegation changed", revision=row["revision"])

    # ------------------------------------------------------------ create
    def create_delegation(self, actor, key, body):
        """Idempotent delegation creation with workspace materialization OUTSIDE DB tx (N-01)."""
        if not key:
            raise err(400, "BAD_REQUEST", "Idempotency-Key header is required")
        if self.closed:
            raise err(503, "NOT_READY", "service is stopping")
        self.refresh_fingerprints()
        request_hash = hashlib.sha256(policy.canonical_json(
            {"action": "create", "id": None, "body": body}).encode()).hexdigest()
        with self.lock:
            existing = self.conn.execute(
                "SELECT request_hash,status_code,response_json FROM delegate_commands "
                "WHERE actor=? AND request_key=?", (actor, key)).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise err(409, "IDEMPOTENCY_CONFLICT", "key was used with different content")
                return existing["status_code"], json.loads(existing["response_json"])
            record = self.preflights.get(body.get("preflight_id"))
        if (record is None or record["actor"] != actor or record["expires"] <= self.clock()
                or record["digest"] != body.get("preflight_digest")):
            raise err(409, "PREFLIGHT_STALE", "preflight is missing, expired or changed")
        payload = record["payload"]
        for name in ("call_limit", "scarce_limit"):
            if name not in body or isinstance(body[name], bool) or body[name] != payload[name]:
                raise policy.invalid("%s must match the preflight" % name, field=name)
        snapshot = payload["roles"]
        policy.validate_limits(payload["call_limit"], payload["scarce_limit"], snapshot)
        if any("role" not in u for u in record["unmet"]):
            raise err(422, "PATTERN_UNAVAILABLE", "pattern or policy is not available",
                      unmet=record["unmet"])
        unmet = self.unmet_capabilities(snapshot, payload["review_mode"], payload["read_mode"])
        if unmet:
            raise err(422, "CAPABILITY_UNVERIFIED", "a required tool is not verified", unmet=unmet)
        did = "D" + secrets.token_hex(6)
        run_dir = self.runs / did
        scope_hash = policy.digest(payload["manifest"])
        view = run_dir / "view" / scope_hash.split(":")[1][:16]
        try:
            workspace.materialize(payload["manifest"], view)       # h1 or nothing, OUTSIDE DB tx!
        except workspace.SnapshotChanged as exc:
            shutil.rmtree(run_dir, ignore_errors=True)
            raise err(409, "SNAPSHOT_CHANGED", "material changed after preflight", path=str(exc))
        committed = False

        def keep():
            nonlocal committed
            committed = True
        try:
            def run():
                res = self.create(actor, body, _prepared=(did, run_dir, view, scope_hash))
                self._on_commit(keep)          # the receipt and the row commit together, or neither does
                return res
            return self.command(actor, key, "create", None, body, run)
        finally:
            if not committed:                  # refused, rolled back, or answered from an earlier receipt
                shutil.rmtree(run_dir, ignore_errors=True)

    def create(self, actor, body, *, _prepared=None):
        record = self.preflights.get(body.get("preflight_id"))
        if (record is None or record["actor"] != actor or record["expires"] <= self.clock()
                or record["digest"] != body.get("preflight_digest")):
            raise err(409, "PREFLIGHT_STALE", "preflight is missing, expired or changed")
        payload = record["payload"]
        for name in ("call_limit", "scarce_limit"):
            if name not in body or isinstance(body[name], bool) or body[name] != payload[name]:
                raise policy.invalid("%s must match the preflight" % name, field=name)
        snapshot = payload["roles"]
        policy.validate_limits(payload["call_limit"], payload["scarce_limit"], snapshot)
        if any("role" not in u for u in record["unmet"]):
            raise err(422, "PATTERN_UNAVAILABLE", "pattern or policy is not available",
                      unmet=record["unmet"])
        unmet = self.unmet_capabilities(snapshot, payload["review_mode"], payload["read_mode"])
        if unmet:
            raise err(422, "CAPABILITY_UNVERIFIED", "a required tool is not verified", unmet=unmet)
        if _prepared is not None:
            did, run_dir, view, scope_hash = _prepared
        else:
            did = "D" + secrets.token_hex(6)
            run_dir = self.runs / did
            scope_hash = policy.digest(payload["manifest"])
            view = run_dir / "view" / scope_hash.split(":")[1][:16]
            try:
                workspace.materialize(payload["manifest"], view)       # h1 or nothing
            except workspace.SnapshotChanged as exc:
                shutil.rmtree(run_dir, ignore_errors=True)
                raise err(409, "SNAPSHOT_CHANGED", "material changed after preflight", path=str(exc))
        scope = {k: payload[k] for k in ("goal", "success_criteria", "review_mode", "read_mode",
                                         "allow_repair", "manifest", "groups", "goal_paths_outside")}
        scope.update(preflight_digest=record["digest"], scope_hash=scope_hash, view=str(view),
                     repairs_used=0, needs_repair=False)
        now = self.clock()
        try:
            c = self.conn
            c.execute(
                "INSERT INTO delegations(id,created_at,updated_at,goal,cwd,run_dir,status,phase,"
                "scope_json,roles_json,pattern,pattern_params_json,call_limit,scarce_limit) "
                "VALUES(?,?,?,?,?,?,'planning','planning',?,?,?,?,?,?)",
                (did, now, now, payload["goal"], payload["manifest"]["root"], str(run_dir),
                 json.dumps(scope, ensure_ascii=False), json.dumps(snapshot, ensure_ascii=False),
                 payload["pattern"],
                 json.dumps(payload["pattern_params"]) if payload["pattern_params"] else None,
                 payload["call_limit"], payload["scarce_limit"]))
            self._event(did, "phase", {"status": "planning", "phase": "planning"})
            # Queue planning if global concurrency is full instead of failing with 429 (§5.3, §9).
            inv = self._claim(did, "Orchestrator", "plan", strict=False)
            if inv is None:
                row = self._row(did)
                reason = self._can_claim(row, snapshot, "plan", snapshot["Orchestrator"]["cost_class"])
                if reason in ("budget", "scarce_budget"):
                    self._refuse(reason)
            self._on_commit(lambda: self.preflights.pop(record["id"], None))    # single use, once it is stored
            row = self._row(did)
            return 202, {"id": did, "revision": row["revision"], "status": row["status"]}, did, ([inv] if inv else [])
        except BaseException:
            shutil.rmtree(run_dir, ignore_errors=True)
            raise

    # ------------------------------------------------------------ budget and claims
    def _synth_hold(self, row, purpose):
        return 0 if purpose == "synthesize" or row["status"] in TERMINAL else 1

    def _can_claim(self, row, snapshot, purpose, cost_class):
        hold = self._synth_hold(row, purpose)
        total = row["used"] + row["reserved"] + 1 + hold
        s_need = 1 if cost_class == "scarce" else 0
        s_hold = hold if snapshot["Synthesizer"]["cost_class"] == "scarce" else 0
        scarce = row["scarce_used"] + row["scarce_reserved"] + s_need + s_hold
        if total > row["call_limit"]:
            return "budget"
        if s_need and scarce > row["scarce_limit"]:
            return "scarce_budget"
        if self._active_count() >= MAX_ACTIVE:
            return "concurrency"
        return None

    def _role_for(self, snapshot, role, slot_id=None):
        if role == "Subagents":
            return next(s for s in snapshot["Subagents"] if s["slot_id"] == slot_id)
        return snapshot[role]

    def _claim(self, did, role, purpose, *, task_id=None, attempt=None, slot_id=None, strict=False):
        """Inside a transaction: check capability, both ledgers and global concurrency,
        then insert one ``starting`` row. Never bypasses MAX_ACTIVE."""
        row = self._row(did)
        snapshot = json.loads(row["roles_json"])
        scope = json.loads(row["scope_json"])
        if not self._role_capability_ok(scope, snapshot, role, slot_id):
            if strict:
                raise err(422, "CAPABILITY_UNVERIFIED", "a required tool is not verified", role=role)
            return None
        cfg = self._role_for(snapshot, role, slot_id)
        blocked = self._can_claim(row, snapshot, purpose, cfg["cost_class"])
        if blocked:
            if strict:
                self._refuse(blocked)
            return None
        inv = "I" + secrets.token_hex(6)
        scarce = 1 if cfg["cost_class"] == "scarce" else 0
        self.conn.execute(
            "INSERT INTO delegate_invocations(id,delegation_id,epoch,plan_version,task_id,attempt,role,"
            "state,purpose,slot_id,cost_class,launch_state,tool,requested_model,effort,scope_hash) "
            "VALUES(?,?,?,?,?,?,?,'starting',?,?,?,'pending',?,?,?,?)",
            (inv, did, row["epoch"], row["plan_version"] or None, task_id, attempt, role, purpose,
             slot_id, cfg["cost_class"], cfg["tool"], cfg["model"], cfg["effort"],
             scope["scope_hash"]))
        self.conn.execute(
            "UPDATE delegations SET reserved=reserved+1, scarce_reserved=scarce_reserved+? WHERE id=?",
            (scarce, did))
        self._budget_event(did)
        return inv

    def _refuse(self, reason):
        if reason == "concurrency":
            raise err(429, "CONCURRENCY_FULL", "all call slots are busy; try again shortly")
        if reason == "capability":
            raise err(422, "CAPABILITY_UNVERIFIED", "a required tool is not verified")
        code = "SCARCE_BUDGET_INSUFFICIENT" if reason == "scarce_budget" else "BUDGET_INSUFFICIENT"
        raise err(422, code, "not enough budget", reason=reason)

    def _budget_event(self, did):
        r = self._row(did)
        self._event(did, "budget", {k: r[k] for k in ("used", "reserved", "call_limit", "scarce_used",
                                                      "scarce_reserved", "scarce_limit")})

    def _release(self, inv):
        """A row that certainly never started: end it and give the reservation back."""
        row = self.conn.execute("SELECT * FROM delegate_invocations WHERE id=?", (inv,)).fetchone()
        scarce = 1 if row["cost_class"] == "scarce" else 0
        self.conn.execute("UPDATE delegate_invocations SET state='canceled', launch_state='not_started', "
                          "ended_at=? WHERE id=?", (self.clock(), inv))
        self.conn.execute("UPDATE delegations SET reserved=reserved-1, scarce_reserved=scarce_reserved-? "
                          "WHERE id=?", (scarce, row["delegation_id"]))
        self._budget_event(row["delegation_id"])

    # ------------------------------------------------------------ running one call
    def _spawn(self, inv):
        if callable(inv):
            t = threading.Thread(target=inv, daemon=True)
        else:
            t = threading.Thread(target=self._run_call, args=(inv,), daemon=True)
        with self.lock:
            self.threads = [th for th in self.threads if th.is_alive()]
            self.threads.append(t)
        t.start()

    def _build_prompt(self, row_dict, inv_dict, task_spec=None, inputs=None, material=None):
        scope = json.loads(row_dict["scope_json"])
        scope["goal"] = row_dict["goal"]
        snapshot = json.loads(row_dict["roles_json"])
        purpose = inv_dict["purpose"]
        if purpose in ("plan", "repair"):
            params = json.loads(row_dict["pattern_params_json"]) if row_dict["pattern_params_json"] else None
            return prompts.plan_prompt(scope, snapshot, row_dict["pattern"], params,
                                       scope.get("last_plan_error") if purpose == "repair" else None)
        if purpose == "execute":
            rounds = (scope.get("decisions") or {}).get(task_spec["id"], [])
            asked = {"decisions": [{"question": r["question"], "options": r["options"], "answer": r["answer"],
                                    **({"note": r["note"]} if r.get("note") else {})}
                                   for r in rounds if r.get("answer") is not None],
                     "may_ask": len(rounds) < prompts.DECISION_ROUNDS_MAX}
            if self._task_access(scope, "Subagents", task_spec) == "text_only":
                # Arena extracts the text; the tool gets no file access
                return prompts.execute_prompt(scope, task_spec, inputs, None, workspace.extract_text(
                    scope["manifest"], scope["view"], paths=task_spec.get("material_paths")), **asked)
            if material is None:                       # never the shared view: a task sees its own selection only
                raise RuntimeError("read tier call without a material directory")
            return prompts.execute_prompt(scope, task_spec, inputs, material["dir"], view_files=material["files"],
                                          **asked)
        frozen = json.loads(row_dict["frozen_inputs_json"])
        return prompts.synthesize_prompt(scope, frozen["results"], frozen["gaps"])

    @staticmethod
    def _normalize_model_id(name):
        """Normalize display name or canonical model id, preserving dots (R-02)."""
        norm = str(name or "").strip().lower()
        slug = "".join(ch if (ch.isalnum() or ch == ".") else "-" for ch in norm)
        while "--" in slug:
            slug = slug.replace("--", "-")
        return slug.strip("-")

    @classmethod
    def _model_matches_request(cls, tool, req_slug, actual_slug):
        """Return True if actual_slug is within the approved scope of req_slug (§3.3, R-02)."""
        if not req_slug or req_slug == policy.DEFAULT_MODEL:
            return True
        if actual_slug == req_slug:
            return True
        # Claude aliases ("opus", "sonnet", "haiku", "fable") resolve to concrete versioned ids
        # like "claude-opus-4-6" or "claude-opus-4-20250514".
        if tool == "claude":
            tier = req_slug[len("claude-"):] if req_slug.startswith("claude-") else req_slug
            if tier in ("opus", "sonnet", "haiku", "fable"):
                prefix = "claude-" + tier
                if actual_slug == prefix or actual_slug.startswith(prefix + "-"):
                    return True
        # Versioned suffix on an explicit prefix (never allowing effort/tier substitution on antigravity)
        if actual_slug.startswith(req_slug + "-"):
            tail = actual_slug[len(req_slug) + 1:]
            if tool == "antigravity" and policy.antigravity_effort(req_slug) != policy.antigravity_effort(actual_slug):
                return False
            if re.fullmatch(r"(?:\d[\d.-]*|latest|preview|exp|v\d[\d.-]*)", tail):
                return True
        return False

    def _verify_actual_model(self, row, inv, adapter, result):
        """Verify actual_model per D15 / D20 / §3.3 / R-02. Returns True if acceptable."""
        actual = result.get("actual_model")
        snapshot = json.loads(row["roles_json"])
        scope = json.loads(row["scope_json"])
        path = self._role_path(snapshot, inv["role"], inv["slot_id"])
        need = {r["role"]: r["required"] for r in policy.verification_requirements(snapshot)}[path]
        out_of_scope = False
        if actual is not None and str(actual).strip():
            actual_slug = self._normalize_model_id(actual)
            req_slug = self._normalize_model_id(inv["requested_model"])
            if inv["tool"] == "antigravity" and policy.gemini_only(snapshot) and not policy.is_gemini_model(actual_slug):
                out_of_scope = True
            elif not self._model_matches_request(inv["tool"], req_slug, actual_slug):
                out_of_scope = True
            else:
                # Cross-tier guard: reject if actual_slug explicitly matches another cost_class on this tool
                my_class = inv["cost_class"]
                for _, r in policy.iter_roles(snapshot):
                    if r["tool"] == inv["tool"] and r["cost_class"] != my_class:
                        other_slug = self._normalize_model_id(r["model"])
                        if other_slug and other_slug != req_slug and self._model_matches_request(
                                inv["tool"], other_slug, actual_slug):
                            out_of_scope = True
                            break
        elif need:
            out_of_scope = True
        if out_of_scope:
            access = self._role_access(scope, inv["role"])
            self.mark_capability_stale(inv["tool"], access, inv["requested_model"])
            return False
        return True

    def _isolate_view_compromise(self, did, scope):
        scope["view_compromised"] = True
        self.conn.execute("UPDATE delegations SET scope_json=? WHERE id=?",
                          (json.dumps(scope, ensure_ascii=False), did))

    def _run_call(self, inv_id):
        # 1a. Check dispatch eligibility in a short transaction (no heavy I/O inside tx).
        spawn, stop = [], False
        with self.tx() as c:
            inv = c.execute("SELECT * FROM delegate_invocations WHERE id=?", (inv_id,)).fetchone()
            if inv is None or inv["state"] != "starting":
                return
            row = self._row(inv["delegation_id"])
            if row["status"] in HALTED or self.closed or inv["cancel_requested_at"]:
                self._release(inv_id)
                if inv["task_id"]:
                    c.execute("UPDATE delegate_attempts SET state='canceled', ended_at=? WHERE delegation_id=? "
                              "AND task_id=? AND attempt=? AND state IN ('claimed','running')",
                              (self.clock(), row["id"], inv["task_id"], inv["attempt"]))
                    c.execute("UPDATE delegate_tasks SET status='pending', reason=NULL "
                              "WHERE delegation_id=? AND id=? AND status='running'", (row["id"], inv["task_id"]))
                spawn, stop = self._after_call(row["id"]), True
            else:
                inv_d = dict(inv)
                row_d = dict(row)
                task_spec = inputs = None
                if inv["purpose"] == "execute":
                    trow = c.execute("SELECT spec_json FROM delegate_tasks WHERE delegation_id=? AND id=?",
                                     (row["id"], inv["task_id"])).fetchone()
                    arow = c.execute(
                        "SELECT input_manifest_json FROM delegate_attempts WHERE delegation_id=? AND task_id=? "
                        "AND attempt=?", (row["id"], inv["task_id"], inv["attempt"])).fetchone()
                    task_spec = json.loads(trow["spec_json"])
                    inputs = json.loads(arow["input_manifest_json"])["inputs"]
        if stop:
            return self._spawn_all(spawn)

        # 1b. Prepare call directory & verify view OUTSIDE any DB transaction (§5.3, §6.3.0).
        scope = json.loads(row_d["scope_json"])
        if inv_d["purpose"] == "execute" and (scope.get("view_compromised")
                                              or not workspace.verify_view(scope["manifest"], scope["view"])):
            with self.tx() as c:
                row = self._row(row_d["id"])
                self._release(inv_id)
                self._isolate_view_compromise(row["id"], scope)
                self._call_failed(row, inv_d, "view_changed")
                spawn = self._after_call(row["id"])
            self._spawn_all(spawn)
            self.tick_all()
            return

        # Everything up to the launch permit is guarded: a step that fails here (no adapter,
        # a directory that cannot be made, a full disk) ends the call and gives its
        # reservation back at once. Nothing has started, so nothing is charged.
        adapter = self.adapters.get(inv_d["tool"])
        call_dir = Path(row_d["run_dir"]) / "calls" / inv_id
        access = (self._task_access(scope, inv_d["role"], task_spec) if inv_d["purpose"] == "execute"
                  else "text_only")
        material = None
        try:
            if adapter is None:
                raise LookupError("no adapter for %s" % inv_d["tool"])
            call_dir = make_call_dir(call_dir)
            if access == "read_files":      # the task's own selection, copied where only this call can read it
                material = workspace.materialize_selection(
                    scope["manifest"], scope["view"], task_spec.get("material_paths"), call_dir / "material")
                material["dir"] = str(call_dir / "material")
            prompt = self._build_prompt(row_d, inv_d, task_spec=task_spec, inputs=inputs, material=material)
            env = adapter.prepare(call_dir)
            secret_markers = adapter.secret_markers(call_dir)
            argv = adapter.argv({"model": inv_d["requested_model"], "effort": inv_d["effort"],
                                 "purpose": inv_d["purpose"], "call_dir": str(call_dir), "prompt": prompt,
                                 "access": access})
            prepare_call_dir(call_dir, argv, prompt, env)
        except Exception as exc:
            reason = "prompt_too_large" if isinstance(exc, PromptTooLarge) else "prepare_failed"
            try:
                if adapter is not None:
                    _cleanup_call(adapter, call_dir)
            except Exception:
                pass
            with self.tx() as c:
                row = self._row(row_d["id"])
                self._release(inv_id)
                self._call_failed(row, inv_d, reason)
                spawn = self._after_call(row["id"])
            self._spawn_all(spawn)
            self.tick_all()
            return

        # 1c. Commit launch_state='permitted' after re-checking stop/cancel in one short tx.
        # The capability is checked again too: it was verified when the call was claimed, and
        # since then another call of the same tool may have reported a model out of scope, or
        # the tool's credential file may have changed.
        self.refresh_fingerprints({inv_d["tool"]})
        revoked = False
        with self.tx() as c:
            inv = c.execute("SELECT * FROM delegate_invocations WHERE id=?", (inv_id,)).fetchone()
            row = self._row(inv["delegation_id"])
            halted = (inv["state"] != "starting" or row["status"] in HALTED or self.closed
                      or inv["cancel_requested_at"])
            revoked = not halted and not self._role_capability_ok(
                json.loads(row["scope_json"]), json.loads(row["roles_json"]), inv["role"], inv["slot_id"])
            if halted or revoked:
                self._release(inv_id)
                if inv["task_id"]:
                    c.execute("UPDATE delegate_attempts SET state='canceled', ended_at=? WHERE delegation_id=? "
                              "AND task_id=? AND attempt=? AND state IN ('claimed','running')",
                              (self.clock(), row["id"], inv["task_id"], inv["attempt"]))
                    c.execute("UPDATE delegate_tasks SET status='pending', reason=NULL "
                              "WHERE delegation_id=? AND id=? AND status='running'", (row["id"], inv["task_id"]))
                spawn, stop = self._after_call(row["id"]), True
            else:
                c.execute("UPDATE delegate_invocations SET launch_state='permitted', process_identity_json=? "
                          "WHERE id=?", (json.dumps({"host_boot_id": host_boot_id()}), inv_id))
        if stop:
            _cleanup_call(adapter, call_dir)
            self._spawn_all(spawn)
            if revoked:
                self.tick_all()             # reports the capability wait for a plan or synthesis call
            return

        # Start launchpad outside any transaction. If it cannot be spawned, or its handshake
        # cannot be read, it never received GO: the target did not run. Only when the launchpad
        # itself cannot be confirmed gone is the call held as ``unknown`` (same rule as recover()).
        launch = Launch(call_dir, env)
        launch_gone = True
        try:
            identity = launch.start()
        except Exception:
            identity = None
        if identity is None:
            try:
                launch_gone = launch.abort()
            except Exception:
                launch_gone = False

        # 2. Commit ``started`` (counted as used) before the GO byte is sent; NEVER wait on abort inside tx.
        abort_launch = False
        with self.tx() as c:
            inv = c.execute("SELECT * FROM delegate_invocations WHERE id=?", (inv_id,)).fetchone()
            row = self._row(inv["delegation_id"])
            stopping = row["status"] in HALTED or self.closed or bool(inv["cancel_requested_at"])
            if identity is None and not launch_gone:
                scarce = 1 if inv["cost_class"] == "scarce" else 0
                pid = launch.proc.pid if launch.proc else None
                c.execute("UPDATE delegate_invocations SET state='unknown', launch_state='uncertain', "
                          "process_identity_json=? WHERE id=?",
                          (json.dumps({"host_boot_id": host_boot_id(), "pid": pid, "pgid": pid}), inv_id))
                c.execute("UPDATE delegations SET reserved=reserved-1, used=used+1, "
                          "scarce_reserved=scarce_reserved-?, scarce_used=scarce_used+? WHERE id=?",
                          (scarce, scarce, row["id"]))
                self._budget_event(row["id"])
                self._event(row["id"], "invocation", {"id": inv_id, "state": "unknown"})
                self.unknown[inv_id] = launch
                return                       # keeps slot, role and concurrency until cleared
            if identity is None or stopping:
                abort_launch = identity is not None
                self._release(inv_id)
                if identity is None and not stopping:
                    self._call_failed(row, inv, "launch_failed")
                elif inv["task_id"] and stopping and row["status"] not in ("canceling", "draining"):
                    c.execute("UPDATE delegate_attempts SET state='canceled', ended_at=? WHERE delegation_id=? "
                              "AND task_id=? AND attempt=? AND state IN ('claimed','running')",
                              (self.clock(), row["id"], inv["task_id"], inv["attempt"]))
                    c.execute("UPDATE delegate_tasks SET status='pending', reason=NULL "
                              "WHERE delegation_id=? AND id=? AND status='running'", (row["id"], inv["task_id"]))
                spawn, stop = self._after_call(row["id"]), True
            else:                           # same transaction as the stop check above
                scarce = 1 if inv["cost_class"] == "scarce" else 0
                c.execute("UPDATE delegate_invocations SET state='running', launch_state='started', "
                          "started_at=?, process_identity_json=? WHERE id=?",
                          (self.clock(), json.dumps(identity), inv_id))
                c.execute("UPDATE delegations SET reserved=reserved-1, used=used+1, "
                          "scarce_reserved=scarce_reserved-?, scarce_used=scarce_used+? WHERE id=?",
                          (scarce, scarce, row["id"]))
                self._budget_event(row["id"])
                self._event(row["id"], "invocation", {"id": inv_id, "role": inv["role"],
                                                      "purpose": inv["purpose"],
                                                      "slot_id": inv["slot_id"], "state": "running"})
                self.launches[inv_id] = launch
        if stop:
            if abort_launch:
                launch.abort()
            _cleanup_call(adapter, call_dir)
            if not self.closed:
                self._spawn_all(spawn)
            return

        launch.go()
        # 3. Wait, reap, read stdout/stderr, parse & verify view OUTSIDE any transaction (§5.3, §8.4).
        # Wrap the entire post-start section so cleanup & DB settlement ALWAYS run (R-03, R-04, N-10).
        code = None
        ended_at = self.clock()
        timed_out = False
        gone = False
        raw_stdout = b""
        raw_stderr = b""
        result = {"ok": False, "error": "timeout", "text": ""}
        view_ok = True
        echo_detected = False
        cleaned = False
        try:
            code = launch.wait(self.call_timeout)
            ended_at = self.clock()
            timed_out = code is None
            gone = launch.end(code)             # stops a timeout; clears up behind a normal exit
            # The same machine evidence recover() asks for after a restart: leader gone, group
            # gone, launcher.lock free. A helper that left the group but still holds the lock
            # can still read this call's directory, so the call is not over yet.
            deadline = time.time() + EXIT_EVIDENCE_GRACE
            while gone and not exit_evidence(call_dir, identity)["ok"]:
                if time.time() >= deadline:
                    gone = False
                    break
                time.sleep(0.05)
            if gone:
                # Re-collect secret markers BEFORE cleanup in case the CLI refreshed its token in home/ (N-10).
                all_markers = set(secret_markers or ())
                try:
                    all_markers.update(adapter.secret_markers(call_dir) or ())
                except Exception:
                    pass
                try:
                    raw_stdout = launch.stdout()
                except OSError:
                    raw_stdout = b""
                try:
                    stderr_path = call_dir / "stderr.bin"
                    raw_stderr = stderr_path.read_bytes() if stderr_path.exists() else b""
                except OSError:
                    raw_stderr = b""
                if not timed_out:
                    try:
                        parsed = _call_parse(adapter, raw_stdout, code, call_dir, access)
                        if not isinstance(parsed, dict):
                            result = {"ok": False, "error": "parse_error", "text": ""}
                        else:
                            result = parsed
                    except Exception:
                        result = {"ok": False, "error": "parse_error", "text": ""}
                    # A tool that refused one of its options is named as such, with the option.
                    result = classify_rejection(result, code, raw_stderr.decode("utf-8", "replace"))
                    if inv_d["purpose"] == "execute" and result.get("ok"):
                        view_ok = workspace.verify_view(scope["manifest"], scope["view"]) and (
                            material is None or workspace.verify_view(material, material["dir"]))
                    if inv_d["purpose"] == "synthesize" and result.get("ok"):
                        if scope.get("manifest") and Path(scope["manifest"]["root"]).is_dir():
                            result["source_drift"] = workspace.check_drift(scope["manifest"])
                # Check raw stdout/stderr AND parsed text for credential echo; scrub call_dir files on hit (R-04).
                if all_markers:
                    blobs = (
                        result.get("text", "") if isinstance(result.get("text"), str) else "",
                        raw_stdout.decode("utf-8", "replace"),
                        raw_stderr.decode("utf-8", "replace"),
                    )
                    if _contains_secret(blobs, all_markers):
                        echo_detected = True
                        _scrub_call_io(call_dir)
                        result = dict(result, ok=False, error="credential_echo_blocked", text="")
        except Exception:
            if not gone:
                try:
                    gone = launch.terminate()
                except Exception:
                    gone = False
            result = {"ok": False, "error": "internal_error", "text": ""}
        finally:
            if gone:
                try:
                    _cleanup_call(adapter, call_dir)   # projected credentials do not outlive the process (R-03)
                    cleaned = True
                except Exception:
                    pass

        if self.closed:
            # Service is stopping: a call ended by shutdown is not a task failure.
            # Its rows stay as they are and the next start takes them over.
            return
        try:
            spawn = self._settle_call(inv_d, launch, adapter, result, code=code, ended_at=ended_at, gone=gone,
                                      timed_out=timed_out, echo_detected=echo_detected, view_ok=view_ok)
        except Exception:
            # Storing the outcome failed (an artifact that cannot be written, a handler error)
            # and that transaction rolled back. The process is over; leaving the row ``running``
            # would hold its slot until a restart. End the call in the plainest way instead.
            spawn = self._settle_call(inv_d, launch, adapter, {"ok": False, "error": "internal_error", "text": ""},
                                      code=code, ended_at=ended_at, gone=gone, timed_out=timed_out,
                                      echo_detected=False, view_ok=True)
        if spawn is None:
            return
        self._spawn_all(spawn)
        self.tick_all()

    def _settle_call(self, inv_d, launch, adapter, result, *, code, ended_at, gone, timed_out, echo_detected,
                     view_ok):
        """One transaction that ends a call whose process has been waited for. Returns the
        calls to launch next, or None when the exit is unconfirmed and the call stays held."""
        inv_id = inv_d["id"]
        with self.tx() as c:
            self._on_commit(lambda: self.launches.pop(inv_id, None))
            spawn = []
            row = self._row(inv_d["delegation_id"])
            inv = c.execute("SELECT * FROM delegate_invocations WHERE id=?", (inv_id,)).fetchone()
            if not gone:
                self.unknown[inv_id] = launch
                c.execute("UPDATE delegate_invocations SET state='unknown' WHERE id=?", (inv_id,))
                self._event(row["id"], "invocation", {"id": inv_id, "state": "unknown"})
                return None                  # keeps slot, role and concurrency until cleared
            cancel_req = inv["cancel_requested_at"]
            cancel_sent = inv["cancel_sent_at"]
            beat_stop = (bool(result.get("ok")) and not timed_out and code == 0 and not echo_detected
                         and (not cancel_req or (cancel_sent is not None and ended_at < cancel_sent)
                              or (cancel_sent is None and row["status"] not in ("stopping", "draining"))))
            if row["status"] in ("canceling", *TERMINAL):
                c.execute("UPDATE delegate_invocations SET state='canceled', ended_at=?, exit_code=? "
                          "WHERE id=?", (self.clock(), code, inv_id))
            elif cancel_req and not beat_stop:
                # Stop/drain requested: any timeout, non-zero exit, failed parse, or completion after signal is interrupted.
                c.execute("UPDATE delegate_invocations SET state='interrupted', ended_at=?, exit_code=? "
                          "WHERE id=?", (self.clock(), code, inv_id))
            else:
                actual_model = result.get("actual_model")
                # Check secret echo, actual_model scope, and view integrity before accepting.
                if echo_detected:
                    result = dict(result, ok=False, error="credential_echo_blocked", text="")
                elif result.get("ok") and not self._verify_actual_model(row, inv, adapter, result):
                    result = dict(result, ok=False, error="model_out_of_scope", text="")
                elif result.get("ok") and inv["purpose"] == "execute":
                    cur_scope = json.loads(row["scope_json"])
                    if not view_ok or cur_scope.get("view_compromised"):
                        self._isolate_view_compromise(row["id"], cur_scope)
                        result = dict(result, ok=False, error="view_changed", text="")
                c.execute("UPDATE delegate_invocations SET state=?, actual_model=?, ended_at=?, exit_code=?, "
                          "error_json=? WHERE id=?",
                          ("succeeded" if result["ok"] else "failed", actual_model, self.clock(), code,
                           None if result["ok"] else json.dumps(dict(
                               {"code": result["error"]},
                               **({"option": result["option"], "kind": result.get("rejection")}
                                  if result.get("option") else {}))), inv_id))
                handler = {"plan": self._on_plan, "repair": self._on_plan, "execute": self._on_execute,
                           "synthesize": self._on_synthesize}[inv["purpose"]]
                extra_spawn = []
                if result["ok"]:
                    extra_spawn = handler(row, inv, result) or []
                else:
                    self._call_failed(row, inv, result["error"])
                spawn = list(extra_spawn)
            self._event(row["id"], "invocation", {"id": inv_id, "state": "ended"})
            spawn += self._after_call(row["id"]) or []
        return spawn

    def _spawn_all(self, spawn):
        for nxt in spawn or ():
            if nxt:
                self._spawn(nxt)

    def _after_call(self, did):
        """Inside a transaction: settle cancel, or let the scheduler move on."""
        row = self._row(did)
        if row["status"] == "canceling":
            self._settle_cancel(did)
            return []
        if row["status"] == "stopping":
            self._settle_stop(did)
            return []
        if row["status"] == "draining":
            return self._settle_drain(did)
        return self._schedule(did)

    # ------------------------------------------------------------ artifacts
    def _artifact(self, did, inv_id, kind, text):
        aid = "A" + secrets.token_hex(6)
        rel = "artifacts/%s.txt" % aid
        path = Path(self._row(did)["run_dir"]) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        data = text.encode("utf-8")
        tmp = path.with_name(path.name + ".tmp")            # written whole, synced, then renamed into place
        try:
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self.conn.execute(
            "INSERT INTO delegate_artifacts(delegation_id,id,invocation_id,kind,state,relative_path,sha256,"
            "bytes,published_bytes,manifest_json,created_at) VALUES(?,?,?,?,'sealed',?,?,?,?,'{}',?)",
            (did, aid, inv_id, kind, rel, hashlib.sha256(data).hexdigest(), len(data), len(data),
             self.clock()))
        self._event(did, "artifact", {"id": aid, "kind": kind, "bytes": len(data)})
        return aid

    # ------------------------------------------------------------ planning
    def _read_artifact(self, did, row):
        """The published bytes of a sealed artifact, or ValueError when the file is
        missing or no longer what was registered. Every consumer reads through here:
        a file changed after it was sealed is never handed on or served."""
        try:
            data = (Path(self._row(did)["run_dir"]) / row["relative_path"]).read_bytes()
        except OSError:
            raise ValueError("artifact file is missing")
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise ValueError("artifact file does not match its digest")
        return data

    def _handed_on(self, did, artifact_id, budget=DETAIL_BUDGET):
        """What a consumer of this result receives besides the summary (§6.4):
        its limits first, then its sources, within ``budget``. Whole items
        only; anything left out is counted, never dropped silently. A result
        whose file is gone hands on nothing and says so."""
        row = self.conn.execute(
            "SELECT relative_path, purged_at, sha256 FROM delegate_artifacts WHERE delegation_id=? AND id=?",
            (did, artifact_id)).fetchone()
        if row is None or row["purged_at"] is not None:
            return {"unresolved": [], "evidence": [], "detail_omitted": {"unavailable": True}}
        try:
            data = json.loads(self._read_artifact(did, row).decode("utf-8"))
        except ValueError:                          # missing, changed since it was sealed, or not JSON
            return {"unresolved": [], "evidence": [],
                    "detail_omitted": {"unavailable": True, "integrity_failed": True}}
        out, left, omitted = {}, budget, {}
        for key in ("unresolved", "evidence"):
            kept = []
            items = data.get(key) if isinstance(data.get(key), list) else []
            for i, item in enumerate(items):
                size = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
                if size > left:
                    omitted[key] = len(items) - i
                    left = 0
                    break
                kept.append(item)
                left -= size
            out[key] = kept
        if omitted:
            out["detail_omitted"] = omitted
        if data.get("format_repaired") is True:     # the consumer is told the text was repaired before parsing
            out["format_repaired"] = True
        return out

    @staticmethod
    def _check_material_paths(plan, scope):
        """A task may narrow the approved manifest, never name anything outside it (v5.5 M55-001)."""
        for i, task in enumerate(plan["tasks"]):
            missing = workspace.unknown_paths(scope["manifest"], task.get("material_paths"))
            if missing:
                raise policy.invalid("material_paths names a path outside the approved material",
                                     field="tasks[%d].material_paths" % i, paths=missing[:5])

    @staticmethod
    def _task_materials(scope, spec):
        text = scope.get("read_mode") == "text" or "read_files" not in (spec.get("requested_access") or ["read_files"])
        return workspace.selection_summary(scope["manifest"], spec.get("material_paths"),
                                           workspace.TEXT_BUDGET if text else None)

    def _fail(self, did, phase, code, **details):
        self._set_status(did, "failed", phase=phase,
                         error_json=json.dumps({"code": code, "details": details}, ensure_ascii=False))

    def _on_plan(self, row, inv, result):
        did = row["id"]
        scope, snapshot = json.loads(row["scope_json"]), json.loads(row["roles_json"])
        params = json.loads(row["pattern_params_json"]) if row["pattern_params_json"] else None
        parsed = {}
        try:
            plan = policy.validate_plan(policy.parse_plan_text(result["text"], info=parsed), snapshot,
                                        pattern=row["pattern"], pattern_params=params,
                                        review_mode=scope["review_mode"])
            self._check_material_paths(plan, scope)
        except PolicyError as exc:
            detail = {"message": str(exc), **exc.details}
            if row["status"] != "planning":
                return []                      # stopping: a later resume plans again
            if inv["purpose"] == "plan" and scope["allow_repair"] and not scope["repairs_used"]:
                scope.update(repairs_used=1, last_plan_error=detail, needs_repair=True)
                self.conn.execute("UPDATE delegations SET scope_json=? WHERE id=?",
                                  (json.dumps(scope, ensure_ascii=False), did))
                blocked = self._can_claim(self._row(did), snapshot, "repair",
                                          snapshot["Orchestrator"]["cost_class"])
                if blocked in ("budget", "scarce_budget"):
                    code = "SCARCE_BUDGET_INSUFFICIENT" if blocked == "scarce_budget" else "BUDGET_INSUFFICIENT"
                    self._fail(did, "planning", code, plan_error=detail)
                    return []
                nxt = self._claim(did, "Orchestrator", "repair")
                if nxt:
                    scope["needs_repair"] = False
                    self.conn.execute("UPDATE delegations SET scope_json=? WHERE id=?",
                                      (json.dumps(scope, ensure_ascii=False), did))
                    return [nxt]
                return []                      # concurrency full: tick_all will claim repair when a slot frees
            self._fail(did, "planning", "PLAN_INVALID", **detail)
            return []
        self._insert_draft(did, plan, row["pattern"], row["call_limit"], row["scarce_limit"],
                           format_repaired=bool(parsed.get("repaired")))
        if row["status"] == "planning":
            self._set_status(did, "awaiting_approval")
        return []

    def _plan_digest(self, row, body, pattern, call_limit, scarce_limit):
        scope = json.loads(row["scope_json"])
        return policy.digest({"plan": body, "pattern": pattern, "roles": json.loads(row["roles_json"]),
                              "preflight_digest": scope["preflight_digest"],
                              "review_mode": scope["review_mode"],
                              "call_limit": call_limit, "scarce_limit": scarce_limit})

    def _insert_draft(self, did, plan, pattern, call_limit, scarce_limit, format_repaired=False):
        row = self._row(did)
        c = self.conn
        c.execute("UPDATE delegate_plans SET state='superseded' WHERE delegation_id=? AND state='draft'", (did,))
        version = c.execute("SELECT COALESCE(MAX(version),0)+1 FROM delegate_plans WHERE delegation_id=?",
                            (did,)).fetchone()[0]
        body = dict(plan, pattern=pattern, coordination={"enabled": False, "max_rounds": 0,
                                                         "triggers": [], "checkpoint_task_ids": []})
        dg = self._plan_digest(row, body, pattern, call_limit, scarce_limit)
        c.execute(
            "INSERT INTO delegate_plans(delegation_id,version,body_json,scope_json,digest,review_mode,"
            "pattern,state,created_at) VALUES(?,?,?,?,?,?,?,'draft',?)",
            (did, version, json.dumps(body, ensure_ascii=False),
             json.dumps({"call_limit": call_limit, "scarce_limit": scarce_limit}), dg,
             json.loads(row["scope_json"])["review_mode"], pattern, self.clock()))
        self._event(did, "plan", {"version": version, "digest": dg, "pattern": pattern,
                                  "tasks": len(plan["tasks"]),
                                  **({"format_repaired": True} if format_repaired else {})})
        return version, dg

    def _draft(self, did):
        return self.conn.execute("SELECT * FROM delegate_plans WHERE delegation_id=? AND state='draft'",
                                 (did,)).fetchone()

    def plan_preview(self, actor, did, body):
        def run():
            row = self._row(did)
            self._check_revision(row, body)
            if row["status"] != "awaiting_approval" or row["plan_version"] != 0:
                raise err(409, "STATE_NOT_ALLOWED", "plan cannot be edited now")
            snapshot, scope = json.loads(row["roles_json"]), json.loads(row["scope_json"])
            pattern = self._draft(did)["pattern"]
            if "pattern" in body:
                if body["pattern"] != "auto":
                    raise policy.invalid("pattern can only be relaxed to auto", field="pattern")
                pattern = "auto"
            limits = {}
            for name in ("call_limit", "scarce_limit"):
                value = body.get(name, row[name])
                if isinstance(value, bool) or not isinstance(value, int) or value < row[name]:
                    raise policy.invalid("%s cannot be lowered" % name, field=name)
                limits[name] = value
            policy.validate_limits(limits["call_limit"], limits["scarce_limit"], snapshot)
            params = json.loads(row["pattern_params_json"]) if row["pattern_params_json"] else None
            source = body.get("plan")
            if not isinstance(source, dict):
                raise policy.invalid("plan is required", field="plan")
            source = {k: v for k, v in source.items() if k in ("schema_version", "tasks")}
            plan = policy.validate_plan(source, snapshot, pattern=pattern, pattern_params=params,
                                        review_mode=scope["review_mode"])
            self._check_material_paths(plan, scope)
            self._insert_draft(did, plan, pattern, **limits)
            self.conn.execute("UPDATE delegations SET revision=revision+1 WHERE id=?", (did,))
            return 200, self.snapshot(did), did, []
        return self.command(actor, body.pop("_key", None), "plan_preview", did, body, run)

    def _base_shortfall(self, row, draft, snapshot, limits):
        tasks = json.loads(draft["body_json"])["tasks"]
        slots = {s["slot_id"]: s for s in snapshot["Subagents"]}
        need = len(tasks) + 1
        s_need = (sum(1 for t in tasks if slots[t["slot_id"]]["cost_class"] == "scarce")
                  + (1 if snapshot["Synthesizer"]["cost_class"] == "scarce" else 0))
        return (row["used"] + need - limits["call_limit"],
                row["scarce_used"] + s_need - limits["scarce_limit"])

    def approve(self, actor, did, body):
        def run():
            c = self.conn
            row = self._row(did)
            self._check_revision(row, body)
            draft = self._draft(did)
            if row["status"] != "awaiting_approval" or draft is None:
                raise err(409, "STATE_NOT_ALLOWED", "nothing to approve")
            if body.get("plan_version") != draft["version"] or body.get("plan_digest") != draft["digest"]:
                raise err(409, "PLAN_DIGEST_STALE", "preview again before approving",
                          plan_version=draft["version"])
            limits = json.loads(draft["scope_json"])
            if limits["call_limit"] < row["call_limit"] or limits["scarce_limit"] < row["scarce_limit"]:
                raise err(409, "PLAN_DIGEST_STALE", "limits were raised; preview again",
                          plan_version=draft["version"])
            for name in ("call_limit", "scarce_limit"):
                if isinstance(body.get(name), bool) or body.get(name) != limits[name]:
                    raise policy.invalid("%s must match the approved digest" % name, field=name)
            snapshot = json.loads(row["roles_json"])
            short, s_short = self._base_shortfall(row, draft, snapshot, limits)
            if short > 0:
                raise err(422, "BUDGET_INSUFFICIENT", "call_limit does not cover the base path",
                          shortfall=short)
            if s_short > 0:
                raise err(422, "SCARCE_BUDGET_INSUFFICIENT", "scarce_limit does not cover the base path",
                          shortfall=s_short)
            now = self.clock()
            c.execute("UPDATE delegate_plans SET state='approved', approved_by=?, approved_at=? "
                      "WHERE delegation_id=? AND version=?", (actor, now, did, draft["version"]))
            for idx, task in enumerate(json.loads(draft["body_json"])["tasks"]):
                c.execute(
                    "INSERT INTO delegate_tasks(delegation_id,id,introduced_version,idx,spec_json,slot_id,"
                    "spec_version,must_review,status) VALUES(?,?,?,?,?,?,?,0,'pending')",
                    (did, task["id"], draft["version"], idx, json.dumps(task, ensure_ascii=False),
                     task["slot_id"], draft["version"]))
            c.execute("UPDATE delegations SET call_limit=?, scarce_limit=? WHERE id=?",
                      (limits["call_limit"], limits["scarce_limit"], did))
            self._set_status(did, "running", phase="execution")
            spawns = self._schedule(did)
            return 200, self.snapshot(did), did, spawns
        return self.command(actor, body.pop("_key", None), "approve", did, body, run)

    def reject(self, actor, did, body):
        """Rejecting the initial plan follows the cancel flow."""
        def run():
            row = self._row(did)
            self._check_revision(row, body)
            if row["status"] != "awaiting_approval" or row["plan_version"] != 0:
                raise err(409, "STATE_NOT_ALLOWED", "nothing to reject")
            stops = self._begin_cancel(did, actor)
            return 200, self.snapshot(did), did, stops
        return self.command(actor, body.pop("_key", None), "reject", did, body, run)

    # ------------------------------------------------------------ cancel
    def cancel(self, actor, did, body):
        def run():
            row = self._row(did)
            if row["status"] in ("canceling", "canceled"):
                return 200, self.snapshot(did), did, []
            if row["status"] in ("done", "failed"):
                raise err(409, "STATE_NOT_ALLOWED", "delegation already ended")
            stops = self._begin_cancel(did, actor)
            return 200, self.snapshot(did), did, stops
        return self.command(actor, body.pop("_key", None), "cancel", did, body, run)

    def _begin_cancel(self, did, actor):
        c = self.conn
        c.execute("UPDATE delegations SET intent='cancel' WHERE id=?", (did,))
        self._set_status(did, "canceling")
        stops = self._stop_calls(did)
        if self._active_count(did) == 0:
            self._settle_cancel(did)
        return stops

    def _settle_cancel(self, did):
        """Only once every call is reaped: no terminal state before cleanup."""
        if self._active_count(did):
            return
        c = self.conn
        c.execute("UPDATE delegate_tasks SET status='canceled', verdict=NULL, resume_approval_required=0 "
                  "WHERE delegation_id=? AND status IN ('pending','blocked','running','awaiting_review',"
                  "'reviewing','redo')", (did,))
        c.execute("UPDATE delegate_attempts SET state='canceled', ended_at=? WHERE delegation_id=? "
                  "AND state IN ('claimed','running')", (self.clock(), did))
        c.execute("UPDATE delegate_plans SET state='rejected' WHERE delegation_id=? AND state='draft'", (did,))
        self._event(did, "phase", {"audit": "intent cancel completed"})
        self._set_status(did, "canceled", intent=None)

    # ------------------------------------------------------------ scheduling
    def tick_all(self):
        spawn = []
        if self.closed:
            return
        self.refresh_fingerprints()
        with self.lock:
            if self.closed:
                return
            for row in self.conn.execute(
                    "SELECT id, status FROM delegations WHERE status IN ('planning','running','synthesizing')"
            ).fetchall():
                with self.tx():
                    did = row["id"]
                    cur = self._row(did)
                    if cur["status"] == "running":
                        spawn += self._schedule(did)
                    elif cur["status"] == "planning" and self._active_count(did) == 0 and self._draft(did) is None:
                        scope = json.loads(cur["scope_json"])
                        snapshot = json.loads(cur["roles_json"])
                        if not self._role_capability_ok(scope, snapshot, "Orchestrator"):
                            self._set_status(did, "needs_attention", reason="capability")
                        else:
                            purpose = "repair" if scope.get("needs_repair") else "plan"
                            inv = self._claim(did, "Orchestrator", purpose)
                            if inv:
                                if scope.get("needs_repair"):
                                    scope["needs_repair"] = False
                                    self.conn.execute("UPDATE delegations SET scope_json=? WHERE id=?",
                                                      (json.dumps(scope, ensure_ascii=False), did))
                                spawn.append(inv)
                    elif cur["status"] == "synthesizing" and self._active_count(did) == 0:
                        scope = json.loads(cur["scope_json"])
                        snapshot = json.loads(cur["roles_json"])
                        if not self._role_capability_ok(scope, snapshot, "Synthesizer"):
                            self._set_status(did, "needs_attention", reason="capability")
                        else:
                            inv = self._claim(did, "Synthesizer", "synthesize")
                            if inv:
                                spawn.append(inv)
                            elif self._can_claim(self._row(did), snapshot, "synthesize",
                                                 snapshot["Synthesizer"]["cost_class"]) in ("budget", "scarce_budget"):
                                # Not a wait that ends by itself: say so, and let a raise or a rebind continue.
                                self._set_status(did, "needs_attention", reason="budget")
        self._spawn_all(spawn)

    def _schedule(self, did, *, dry_check=False):
        """Inside a transaction. Returns invocation ids to launch after commit.
        With ``dry_check`` it only answers what a real pass would do and writes
        nothing: no task row, no wait reason, no event."""
        spawn = []
        row = self._row(did)
        if row["status"] != "running" and not dry_check:
            return spawn
        c = self.conn
        tasks = [dict(t) for t in c.execute(
            "SELECT * FROM delegate_tasks WHERE delegation_id=? ORDER BY idx", (did,)).fetchall()]
        by_id = {t["id"]: t for t in tasks}
        specs = {t["id"]: json.loads(t["spec_json"]) for t in tasks}
        # dependency recompute in topological order; every blocker root cause is deduplicated and kept
        order = policy.topological_order(list(specs.values()))
        for tid in order:
            t = by_id[tid]
            if t["status"] not in ("pending", "blocked") or t["resume_approval_required"]:
                continue
            roots, seen_roots = [], set()
            for dep in specs[tid]["depends_on"]:
                p = by_id[dep]
                items = []
                if p["status"] in ("failed", "canceled", "skipped"):
                    items = [{"task": dep, "cause": p["status"]}]
                elif p["status"] == "blocked":
                    items = json.loads(p["blockers_json"])
                elif p["status"] == "done" and p["verdict"] not in USABLE:
                    items = [{"task": dep, "cause": p["verdict"]}]
                for item in items:
                    key = (item["task"], item["cause"])
                    if key not in seen_roots:
                        seen_roots.add(key)
                        roots.append(item)
            status = "blocked" if roots else "pending"
            blockers = json.dumps(roots)
            if status != t["status"] or blockers != t["blockers_json"]:
                t["status"], t["blockers_json"] = status, blockers
                if not dry_check:
                    c.execute("UPDATE delegate_tasks SET status=?, blockers_json=? WHERE delegation_id=? AND id=?",
                              (status, blockers, did, tid))
                    self._event(did, "task_status", {"task_id": tid, "status": status, "blockers": roots})
        snapshot = json.loads(row["roles_json"])
        scope = json.loads(row["scope_json"])
        busy = {r["slot_id"] for r in c.execute(
            "SELECT slot_id FROM delegate_invocations WHERE delegation_id=? AND role='Subagents' AND state IN "
            "('reserved','starting','running','collecting','unknown')", (did,)).fetchall()}
        starved = cap_wait = queued = False
        wait = (lambda *a: None) if dry_check else self._wait
        for t in tasks:
            if t["status"] != "pending" or t["resume_approval_required"]:
                continue
            spec = specs[t["id"]]
            if any(by_id[d]["status"] != "done" or by_id[d]["verdict"] not in USABLE for d in spec["depends_on"]):
                wait(did, t, "dependency"); continue
            if t["slot_id"] in busy:
                wait(did, t, "slot"); continue
            if scope.get("view_compromised") or not self._role_capability_ok(scope, snapshot, "Subagents", t["slot_id"]):
                cap_wait = True
                wait(did, t, "capability"); continue
            cost = self._role_for(snapshot, "Subagents", t["slot_id"])["cost_class"]
            blocked = self._can_claim(self._row(did), snapshot, "execute", cost)
            if blocked:
                starved = starved or blocked in ("budget", "scarce_budget")
                queued = queued or blocked == "concurrency"
                wait(did, t, blocked); continue
            if dry_check:
                return ["__dispatchable__"]
            attempt = t["attempt"] + 1
            inputs, share = [], detail_budget(len(spec["depends_on"]))
            for dep in spec["depends_on"]:
                a = c.execute(
                    "SELECT a.attempt, a.summary, a.artifact_id, f.sha256 FROM delegate_attempts a "
                    "LEFT JOIN delegate_artifacts f ON f.delegation_id=a.delegation_id AND f.id=a.artifact_id "
                    "WHERE a.delegation_id=? AND a.task_id=? AND a.attempt=?",
                    (did, dep, by_id[dep]["accepted_attempt"])).fetchone()
                inputs.append({"task_id": dep, "attempt": a["attempt"], "artifact_id": a["artifact_id"],
                               "sha256": a["sha256"], "summary": a["summary"],
                               **self._handed_on(did, a["artifact_id"], share)})
            c.execute("INSERT INTO delegate_attempts(delegation_id,task_id,attempt,state,input_manifest_json,"
                      "created_at) VALUES(?,?,?,'claimed',?,?)",
                      (did, t["id"], attempt, json.dumps({"inputs": inputs}, ensure_ascii=False), self.clock()))
            inv = self._claim(did, "Subagents", "execute", task_id=t["id"], attempt=attempt, slot_id=t["slot_id"])
            if inv is None:
                # Refused between the checks above and the claim: a credential file was rewritten
                # and the tool's capability no longer matches, for one. The attempt row (the call
                # row refers to it, so it has to come first) is taken back and the task keeps
                # waiting. A task is never ``running`` without a call.
                c.execute("DELETE FROM delegate_attempts WHERE delegation_id=? AND task_id=? AND attempt=?",
                          (did, t["id"], attempt))
                again = self._can_claim(self._row(did), snapshot, "execute", cost)
                starved = starved or again in ("budget", "scarce_budget")
                queued = queued or again == "concurrency"
                cap_wait = cap_wait or again is None
                wait(did, t, again or "capability"); continue
            c.execute("UPDATE delegate_tasks SET status='running', attempt=?, reason=NULL WHERE delegation_id=? "
                      "AND id=?", (attempt, did, t["id"]))
            c.execute("UPDATE delegate_attempts SET state='running' WHERE delegation_id=? AND task_id=? AND attempt=?",
                      (did, t["id"], attempt))
            self._event(did, "task_status", {"task_id": t["id"], "slot_id": t["slot_id"], "attempt": attempt,
                                             "status": "running"})
            t["status"] = "running"
            busy.add(t["slot_id"])
            spawn.append(inv)
        if dry_check:
            if queued and not starved and not cap_wait:
                return ["__queued__"]
            if all(t["status"] == "done" and t["verdict"] in USABLE for t in tasks) and tasks:
                return ["__synthesize__"]
            return []
        if spawn or self._active_count(did):
            return spawn
        # nothing in flight and nothing dispatchable
        if all(t["status"] == "done" and t["verdict"] in USABLE for t in tasks):
            nxt = self._start_synthesis(did)
            if nxt:
                spawn.append(nxt)
        elif queued and not starved and not cap_wait:
            pass                                     # waiting on the global call limit only
        else:
            flagged = any(t["status"] == "pending" and t["resume_approval_required"] for t in tasks)
            failed = any(t["status"] == "failed" for t in tasks)
            reason = ("capability" if cap_wait else "budget" if starved else "task_failed" if failed
                      else "approval" if flagged else "gap")
            c.execute("UPDATE delegations SET reason=? WHERE id=?", (reason, did))
            self._set_status(did, "needs_attention")
        return spawn

    def _wait(self, did, task, kind):
        if task["reason"] != kind:
            self.conn.execute("UPDATE delegate_tasks SET reason=? WHERE delegation_id=? AND id=?",
                              (kind, did, task["id"]))
            task["reason"] = kind

    def _on_execute(self, row, inv, result):
        did, tid, attempt = row["id"], inv["task_id"], inv["attempt"]
        try:
            data = prompts.parse_result(result["text"])
        except PolicyError:
            self._call_failed(row, inv, "result_invalid")
            return []
        c = self.conn
        if data.get("decision"):
            # R06. A question is not a result: nothing is handed on and nothing is accepted.
            # The attempt ends as failed, so dependents wait exactly as after any other failure,
            # and the answer runs the task again as a new, budgeted attempt.
            scope = json.loads(row["scope_json"])
            rounds = scope.setdefault("decisions", {}).setdefault(tid, [])
            if len(rounds) >= prompts.DECISION_ROUNDS_MAX:
                self._call_failed(row, inv, "decision_limit")
                return []
            entry = {"attempt": attempt, "question": data["decision"]["question"],
                     "options": data["decision"]["options"], "summary": data["summary"][:2048],
                     "answer": None, "asked_at": self.clock()}
            rounds.append(entry)
            c.execute("UPDATE delegations SET scope_json=? WHERE id=?", (json.dumps(scope, ensure_ascii=False), did))
            c.execute("UPDATE delegate_attempts SET state='failed', summary=?, ended_at=? WHERE delegation_id=? "
                      "AND task_id=? AND attempt=?", (data["summary"], self.clock(), did, tid, attempt))
            c.execute("UPDATE delegate_tasks SET status='failed', reason='needs_decision' WHERE delegation_id=? "
                      "AND id=?", (did, tid))
            self._event(did, "task_status", {"task_id": tid, "attempt": attempt, "status": "failed",
                                             "reason": "needs_decision",
                                             "decision": {"question": entry["question"], "options": entry["options"]}})
            return []
        aid = self._artifact(did, inv["id"], "result", json.dumps(data, ensure_ascii=False, indent=1))
        c.execute("UPDATE delegate_attempts SET state='succeeded', summary=?, artifact_id=?, ended_at=? "
                  "WHERE delegation_id=? AND task_id=? AND attempt=?",
                  (data["summary"], aid, self.clock(), did, tid, attempt))
        # P1: every task is exempt from review by policy, shown as not_reviewed, never as passed
        c.execute("UPDATE delegate_tasks SET status='done', verdict='not_reviewed', accepted_attempt=?, "
                  "reason=NULL WHERE delegation_id=? AND id=?", (attempt, did, tid))
        self._event(did, "task_status", {"task_id": tid, "attempt": attempt, "status": "done",
                                         "verdict": "not_reviewed",
                                         **({"format_repaired": True} if data.get("format_repaired") else {})})
        return []

    def _call_failed(self, row, inv, code):
        did = row["id"]
        purpose = inv["purpose"]
        if purpose in ("plan", "repair"):
            return self._fail(did, "planning", "PLANNING_FAILED", reason=code)
        if purpose == "synthesize":
            return self._fail(did, "synthesis", "SYNTHESIS_FAILED", reason=code)
        c = self.conn
        c.execute("UPDATE delegate_attempts SET state='failed', ended_at=? WHERE delegation_id=? AND task_id=? "
                  "AND attempt=?", (self.clock(), did, inv["task_id"], inv["attempt"]))
        c.execute("UPDATE delegate_tasks SET status='failed', reason=? WHERE delegation_id=? AND id=?",
                  (code, did, inv["task_id"]))
        self._event(did, "task_status", {"task_id": inv["task_id"], "attempt": inv["attempt"],
                                         "status": "failed", "reason": code})

    # ------------------------------------------------------------ synthesis
    def _start_synthesis(self, did, tasks=None):
        """Freeze the real inputs, then claim the one synthesis call (or queue if busy)."""
        c = self.conn
        row = self._row(did)
        scope = json.loads(row["scope_json"])
        tasks = [dict(t) for t in c.execute("SELECT * FROM delegate_tasks WHERE delegation_id=? ORDER BY idx",
                                            (did,)).fetchall()]
        results, gaps = [], []
        share = detail_budget(sum(1 for t in tasks if t["status"] == "done" and t["verdict"] in USABLE))
        for t in tasks:
            if t["status"] == "done" and t["verdict"] in USABLE:
                a = c.execute(
                    "SELECT a.summary, a.artifact_id, f.sha256 FROM delegate_attempts a JOIN delegate_artifacts f "
                    "ON f.delegation_id=a.delegation_id AND f.id=a.artifact_id WHERE a.delegation_id=? "
                    "AND a.task_id=? AND a.attempt=?", (did, t["id"], t["accepted_attempt"])).fetchone()
                results.append({"task_id": t["id"], "attempt": t["accepted_attempt"], "verdict": t["verdict"],
                                "artifact_id": a["artifact_id"], "sha256": a["sha256"],
                                "summary": a["summary"], **self._handed_on(did, a["artifact_id"], share)})
                earlier = [{"attempt": x["attempt"], "outcome": x["outcome"], "reason": x["reason"]}
                           for x in self._attempt_history(did)
                           if x["task_id"] == t["id"] and x["attempt"] < t["accepted_attempt"]]
                if earlier:
                    results[-1]["earlier_attempts"] = earlier
            else:
                gaps.append({"task_id": t["id"], "status": t["status"], "verdict": t["verdict"],
                             "reason": t["reason"], "blockers": json.loads(t["blockers_json"])})
        frozen = {"results": results, "gaps": gaps}
        c.execute("UPDATE delegations SET frozen_inputs_json=? WHERE id=?",
                  (json.dumps(frozen, ensure_ascii=False), did))
        self._set_status(did, "synthesizing", phase="synthesis")
        return self._claim(did, "Synthesizer", "synthesize")

    def _report_header(self, row, frozen, outcome):
        """Server-written head of the report: grade, gaps and evidence index.
        The model's text cannot change any of it."""
        titles = {t["id"]: json.loads(t["spec_json"])["title"] for t in self.conn.execute(
            "SELECT id, spec_json FROM delegate_tasks WHERE delegation_id=?", (row["id"],))}
        n, g = len(frozen["results"]), len(frozen["gaps"])
        grade = ("完整交付 · 未经验收" if outcome == "complete" else "部分交付 · 缺口 %d" % g)
        lines = ["# " + row["goal"], "", "- 交付等级：" + grade,
                 "- 已纳入结果：%d / %d 项任务，均为按策略免审（本阶段未启用自动验收）" % (n, n + g),
                 "- 调用：已用 %d / 上限 %d" % (row["used"], row["call_limit"]), ""]
        scope = json.loads(row["scope_json"])
        notes = []
        if not scope["manifest"]["files"]:
            notes.append("- 材料：工作区为空，执行者未读取任何文件")
        if scope.get("goal_paths_outside"):
            notes.append("- 目标提到但不在工作区内、执行者无法读取的路径：" +
                         "、".join("`%s`" % x for x in scope["goal_paths_outside"]))
        if scope.get("manifest"):                   # text mode, or a text-only task of a read-files delegation
            cut = []
            for t in self.conn.execute("SELECT id, spec_json FROM delegate_tasks WHERE delegation_id=? ORDER BY idx",
                                       (row["id"],)):
                m = self._task_materials(scope, json.loads(t["spec_json"]))
                if m["not_full"]:
                    cut.append("%s（%d / %d 个文件）" % (t["id"], m["not_full"], m["files"]))
            if cut:
                notes.append("- 材料超出 %d 字节预算、未完整提供的任务：%s" % (workspace.TEXT_BUDGET, "、".join(cut)))
        mended = [r["task_id"] for r in frozen["results"] if r.get("format_repaired")]
        if mended:
            notes.append("- 答复经格式修复后才被接受的任务：%s（字符串内的引号或控制字符未转义，"
                         "请对照产物核对引号附近的内容）" % "、".join(mended))
        if notes:
            lines[-1:] = notes + [""]
        drift = frozen.get("source_drift")
        if drift and drift.get("drifted"):
            parts = []
            if drift.get("changed"):
                parts.append("已修改 %d" % len(drift["changed"]))
            if drift.get("deleted"):
                parts.append("已删除 %d" % len(drift["deleted"]))
            if drift.get("added"):
                parts.append("新增 %d" % len(drift["added"]))
            lines += ["- 源目录现场变化（不影响已批准快照）：" + "、".join(parts), ""]
        if g:
            lines += ["## 缺口", "", "| 任务 | 状态 | 原因 |", "|---|---|---|"]
            for x in frozen["gaps"]:
                why = x["reason"] or "、".join(b["task"] for b in x["blockers"]) or ""
                lines.append("| %s %s | %s | %s |" % (x["task_id"], titles.get(x["task_id"], ""), x["status"], why))
            lines.append("")
        lines += ["## 证据索引", "", "| 任务 | attempt | 产物 | SHA-256 |", "|---|---|---|---|"]
        for r in frozen["results"]:
            lines.append("| %s %s | %d | %s | %s |" % (r["task_id"], titles.get(r["task_id"], ""), r["attempt"],
                                                     r["artifact_id"], r["sha256"]))
        lines += self._report_history(row["id"])
        return "\n".join(lines + ["", "---", ""])

    def _attempt_history(self, did):
        """Every attempt with the outcome of the ATTEMPT, not of its call: a call
        can end cleanly and its reply still be refused (``result_invalid``), which
        leaves the call succeeded and the attempt failed (v5.6.1 M561-001). The
        reason is the one announced when the attempt failed."""
        c = self.conn
        why = {}
        for e in c.execute("SELECT payload_json FROM delegate_events WHERE delegation_id=? AND kind='task_status' "
                           "ORDER BY seq", (did,)):
            p = json.loads(e["payload_json"])
            if p.get("status") == "failed" and p.get("attempt") is not None:
                why[(p["task_id"], p["attempt"])] = p.get("reason")
        rows = c.execute(
            "SELECT a.task_id, a.attempt, a.state, i.tool, i.requested_model, i.error_json "
            "FROM delegate_attempts a JOIN delegate_tasks t ON t.delegation_id=a.delegation_id AND t.id=a.task_id "
            "LEFT JOIN delegate_invocations i ON i.delegation_id=a.delegation_id AND i.task_id=a.task_id "
            "AND i.attempt=a.attempt AND i.purpose='execute' WHERE a.delegation_id=? "
            "ORDER BY t.idx, a.attempt, i.started_at", (did,)).fetchall()
        return [{"task_id": x["task_id"], "attempt": x["attempt"], "outcome": x["state"],
                 "tool": x["tool"], "model": x["requested_model"],
                 "reason": why.get((x["task_id"], x["attempt"]))
                           or json.loads(x["error_json"] or "{}").get("code")} for x in rows]

    def _report_history(self, did):
        """Attempts of every task that did not succeed first time, and each role
        change made after approval (v5.4 M54-003). Read from the ledger and the
        event log, so the report shows why an attempt number is above 1."""
        calls = self._attempt_history(did)
        rough = {x["task_id"] for x in calls if x["outcome"] != "succeeded"}
        lines = []
        if rough:
            lines += ["", "## 尝试记录", "", "| 任务 | attempt | 工具 · 模型 | 结果 | 原因 |", "|---|---|---|---|---|"]
            lines += ["| %s | %d | %s · %s | %s | %s |" % (
                x["task_id"], x["attempt"], x["tool"] or "—", x["model"] or "—", x["outcome"],
                x["reason"] or "") for x in calls if x["task_id"] in rough]
        moves = [json.loads(e["payload_json"]) for e in self.conn.execute(
            "SELECT payload_json FROM delegate_events WHERE delegation_id=? AND kind='role_rebound' ORDER BY seq",
            (did,))]
        decided = [(tid, r) for tid, rounds in sorted((json.loads(self._row(did)["scope_json"]).get("decisions")
                                                       or {}).items()) for r in rounds]
        if decided:                                          # R06: what was asked, and what the user chose
            lines += ["", "## 用户决定", ""]
            lines += ["- %s（attempt %d）问：%s　答：%s%s" % (
                tid, r["attempt"], r["question"].replace("\n", " "),
                r["answer"] if r.get("answer") is not None else "未作答",
                ("（补充：%s）" % r["note"].replace("\n", " ")) if r.get("note") else "") for tid, r in decided]
        if moves:
            lines += ["", "## 换绑记录", ""]
            lines += ["- %s：%s · %s → %s · %s" % (m.get("label") or m["role"], m["from"]["tool"], m["from"]["model"],
                                                m["to"]["tool"], m["to"]["model"]) for m in moves]
        return lines

    def _on_synthesize(self, row, inv, result):
        did = row["id"]
        frozen = json.loads(row["frozen_inputs_json"])
        if result.get("source_drift") and result["source_drift"].get("drifted"):
            frozen = dict(frozen, source_drift=result["source_drift"])
        outcome = "partial" if frozen["gaps"] else "complete"
        aid = self._artifact(did, inv["id"], "report",
                             self._report_header(row, frozen, outcome) + "\n" + result["text"])
        self._event(did, "final", {"artifact_id": aid, "outcome": outcome,
                                   "inputs": len(frozen["results"]), "gaps": len(frozen["gaps"])})
        self._set_status(did, "done", outcome=outcome, final_artifact_id=aid, intent=None)
        return []

    # ------------------------------------------------------------ stop, resume, retry
    def _stop_calls(self, did):
        """Mark every active call of this delegation and return post-commit terminate callables (N-12)."""
        c, now = self.conn, self.clock()
        stops = []
        for inv in c.execute("SELECT id FROM delegate_invocations WHERE delegation_id=? AND state IN "
                             "('starting','running','collecting')", (did,)).fetchall():
            c.execute("UPDATE delegate_invocations SET cancel_requested_at=? WHERE id=?", (now, inv["id"]))
            launch = self.launches.get(inv["id"])
            if launch:
                c.execute("UPDATE delegate_invocations SET cancel_sent_at=? WHERE id=?", (now, inv["id"]))
                stops.append(launch.terminate)
        return stops

    def _usable(self, did):
        return self.conn.execute(
            "SELECT COUNT(*) FROM delegate_tasks WHERE delegation_id=? AND status='done' AND verdict IN "
            "('passed','not_reviewed')", (did,)).fetchone()[0]

    def _flagged(self, did):
        return [dict(t) for t in self.conn.execute(
            "SELECT * FROM delegate_tasks WHERE delegation_id=? AND resume_approval_required=1 ORDER BY idx",
            (did,)).fetchall()]

    def _cap_waiting(self, did):
        return [dict(t) for t in self.conn.execute(
            "SELECT * FROM delegate_tasks WHERE delegation_id=? AND status='pending' AND reason='capability' "
            "ORDER BY idx", (did,)).fetchall()]

    def interrupt(self, actor, did, body):
        def run():
            c = self.conn
            row = self._row(did)
            if row["status"] in ("stopping", "interrupted"):
                return 200, self.snapshot(did), did, []
            if row["status"] not in ("planning", "running", "synthesizing"):
                raise err(409, "STATE_NOT_ALLOWED", "only an active phase can be interrupted")
            c.execute("UPDATE delegations SET intent='stop', reason='user_stop' WHERE id=?", (did,))
            self._set_status(did, "stopping")                 # no epoch change
            stops = self._stop_calls(did)
            self._settle_stop(did)
            return 200, self.snapshot(did), did, stops
        return self.command(actor, body.pop("_key", None), "interrupt", did, body, run)

    def _settle_stop(self, did):
        """After every call is reaped: unfinished work waits for the user's confirmation."""
        if self._active_count(did) or self._row(did)["status"] != "stopping":
            return
        c = self.conn
        c.execute("UPDATE delegate_attempts SET state='interrupted', ended_at=? WHERE delegation_id=? "
                  "AND state IN ('claimed','running')", (self.clock(), did))
        for t in c.execute("SELECT id FROM delegate_tasks WHERE delegation_id=? AND status='running'",
                           (did,)).fetchall():
            c.execute("UPDATE delegate_tasks SET status='pending', resume_approval_required=1, reason='approval' "
                      "WHERE delegation_id=? AND id=?", (did, t["id"]))
            self._event(did, "task_status", {"task_id": t["id"], "status": "pending",
                                             "wait": "approval"})
        self._event(did, "phase", {"audit": "intent stop completed"})
        self._set_status(did, "interrupted", intent=None)

    def _task_cost(self, snapshot, task):
        return self._role_for(snapshot, "Subagents", task["slot_id"])["cost_class"]

    @staticmethod
    def _resumable(row, flagged, cap_waiting):
        """When ``resume`` applies. The command and the snapshot's allowed_actions both
        ask here, so the page never hides a recovery the service would accept (§5.1)."""
        status = row["status"]
        if status == "interrupted":
            return True
        if status == "needs_attention" and flagged:
            return True
        if status in ("needs_attention", "running") and cap_waiting:
            return True
        return (status == "needs_attention" and row["reason"] == "capability"
                and row["phase"] in ("planning", "synthesis"))

    def resume(self, actor, did, body):
        def run():
            c = self.conn
            row = self._row(did)
            self._check_revision(row, body)
            snapshot = json.loads(row["roles_json"])
            scope = json.loads(row["scope_json"])
            flagged = self._flagged(did)
            cap_waiting = self._cap_waiting(did)
            takeover = row["status"] == "interrupted"
            if not self._resumable(row, flagged, cap_waiting):
                raise err(409, "STATE_NOT_ALLOWED", "nothing to resume in this state")
            if (takeover or row["status"] == "needs_attention") and row["phase"] == "planning":
                if self._draft(did):
                    if takeover:
                        c.execute("UPDATE delegations SET epoch=epoch+1, reason=NULL WHERE id=?", (did,))
                    else:
                        c.execute("UPDATE delegations SET reason=NULL WHERE id=?", (did,))
                    self._set_status(did, "awaiting_approval")
                    spawn = []
                else:
                    if not self._role_capability_ok(scope, snapshot, "Orchestrator"):
                        self._refuse("capability")
                    purpose = "repair" if scope.get("needs_repair") else "plan"
                    blocked = self._can_claim(row, snapshot, purpose, snapshot["Orchestrator"]["cost_class"])
                    if blocked in ("budget", "scarce_budget"):
                        self._refuse(blocked)
                    if takeover:
                        c.execute("UPDATE delegations SET epoch=epoch+1, reason=NULL WHERE id=?", (did,))
                    else:
                        c.execute("UPDATE delegations SET reason=NULL WHERE id=?", (did,))
                    self._set_status(did, "planning")
                    inv = self._claim(did, "Orchestrator", purpose)
                    if inv and scope.get("needs_repair"):
                        scope["needs_repair"] = False
                        c.execute("UPDATE delegations SET scope_json=? WHERE id=?",
                                  (json.dumps(scope, ensure_ascii=False), did))
                    spawn = [inv] if inv else []
            elif (takeover or row["status"] == "needs_attention") and row["phase"] == "synthesis":
                if not self._role_capability_ok(scope, snapshot, "Synthesizer"):
                    self._refuse("capability")
                blocked = self._can_claim(row, snapshot, "synthesize", snapshot["Synthesizer"]["cost_class"])
                if blocked in ("budget", "scarce_budget"):
                    self._refuse(blocked)
                if takeover:
                    c.execute("UPDATE delegations SET epoch=epoch+1, reason=NULL WHERE id=?", (did,))
                else:
                    c.execute("UPDATE delegations SET reason=NULL WHERE id=?", (did,))
                self._set_status(did, "synthesizing")
                inv = self._claim(did, "Synthesizer", "synthesize")
                spawn = [inv] if inv else []
            else:
                tasks = [dict(t) for t in c.execute(
                    "SELECT * FROM delegate_tasks WHERE delegation_id=? ORDER BY idx", (did,)).fetchall()]
                by_id = {t["id"]: t for t in tasks}
                ready = []
                for t in tasks:
                    if t["status"] != "pending":
                        continue
                    deps = json.loads(t["spec_json"])["depends_on"]
                    if all(by_id[d]["status"] == "done" and by_id[d]["verdict"] in USABLE for d in deps):
                        if takeover or t["resume_approval_required"] or t["reason"] == "capability":
                            ready.append(t)
                if ready:
                    reasons = []
                    for t in ready:
                        if scope.get("view_compromised") or not self._role_capability_ok(
                                scope, snapshot, "Subagents", t["slot_id"]):
                            reasons.append("capability")
                        else:
                            b = self._can_claim(row, snapshot, "execute", self._task_cost(snapshot, t))
                            if b in ("budget", "scarce_budget"):
                                reasons.append(b)
                            else:
                                reasons.append(None)
                    if all(r is not None for r in reasons):
                        self._refuse(reasons[0])
                if takeover:
                    c.execute("UPDATE delegations SET epoch=epoch+1 WHERE id=?", (did,))
                c.execute("UPDATE delegations SET reason=NULL WHERE id=?", (did,))
                if takeover or (row["status"] == "needs_attention" and flagged):
                    c.execute("UPDATE delegate_tasks SET resume_approval_required=0, reason=NULL "
                              "WHERE delegation_id=? AND resume_approval_required=1", (did,))
                if cap_waiting:
                    c.execute("UPDATE delegate_tasks SET reason=NULL "
                              "WHERE delegation_id=? AND status='pending' AND reason='capability'", (did,))
                if row["status"] == "running":
                    c.execute("UPDATE delegations SET revision=revision+1 WHERE id=?", (did,))
                else:
                    self._set_status(did, "running")
                spawn = self._schedule(did)
            return 200, self.snapshot(did), did, spawn
        return self.command(actor, body.pop("_key", None), "resume", did, body, run)

    def _rebind(self, did, role, slot_id, binding):
        """Inside a transaction: point one role (or one slot) of an approved
        delegation at another tool and model. Only an explicit user command gets
        here; nothing in the scheduler changes a binding on its own. Returns True
        when the binding changed."""
        if role not in REBINDABLE:
            raise policy.invalid("this role cannot be changed after approval", field="role")
        if not isinstance(binding, dict) or set(binding) - {"tool", "model", "effort", "cost_class"}:
            raise policy.invalid("binding takes tool, model, effort and cost_class", field="binding")
        if any(not isinstance(v, str) for v in binding.values()):
            raise policy.invalid("binding values must be strings", field="binding")
        c = self.conn
        row = self._row(did)
        old = json.loads(row["roles_json"])
        new = json.loads(row["roles_json"])
        try:
            target = self._role_for(new, role, slot_id)
        except StopIteration:
            raise err(404, "NOT_FOUND", "no such slot")
        before = {k: target[k] for k in ("tool", "model", "effort", "cost_class")}
        tool = binding.get("tool", before["tool"])
        model = binding.get("model", policy.DEFAULT_MODEL if tool != before["tool"] else before["model"])
        peer = next((r["cost_class"] for _, r in policy.iter_roles(old)
                     if r["tool"] == tool and r["model"] == model), "standard")
        target.update(tool=tool, model=model, effort=binding.get("effort", "default"),
                      cost_class=binding.get("cost_class", peer))
        new = policy.normalize_roles(new)                    # same rules a new delegation must pass
        target = self._role_for(new, role, slot_id)
        after = {k: target[k] for k in ("tool", "model", "effort", "cost_class")}
        if after == before:
            return False
        busy_sql = ("SELECT COUNT(*) FROM delegate_invocations WHERE delegation_id=? AND state IN "
                    "('reserved','starting','running','collecting','unknown')")
        if role == "Subagents":
            busy = c.execute(busy_sql + " AND slot_id=?", (did, slot_id)).fetchone()[0]
        else:
            busy = c.execute(busy_sql + " AND role=?", (did, role)).fetchone()[0]
        if busy:
            raise err(409, "STATE_NOT_ALLOWED", "this role has a call in flight; wait for it to end")
        path = self._role_path(new, role, slot_id)
        others = lambda snap: [r for r in policy.verification_requirements(snap) if r["role"] != path]
        if others(old) != others(new) and c.execute(busy_sql, (did,)).fetchone()[0]:
            # A new scarce mark changes how calls of the same tool are verified when they end.
            raise err(409, "STATE_NOT_ALLOWED", "this change affects calls in flight; wait for them to end")
        policy.validate_limits(row["call_limit"], row["scarce_limit"], new)
        if (role == "Synthesizer" and after["cost_class"] == "scarce" and before["cost_class"] != "scarce"
                and row["scarce_used"] + row["scarce_reserved"] + 1 > row["scarce_limit"]):
            # validate_limits only knows the minimum at creation. Scarce calls already made
            # count too: the synthesis call must still fit, or it could never be claimed.
            raise err(422, "SCARCE_BUDGET_INSUFFICIENT", "not enough scarce budget left for the synthesis call",
                      reason="scarce_budget", scarce_used=row["scarce_used"] + row["scarce_reserved"],
                      scarce_limit=row["scarce_limit"])
        scope = json.loads(row["scope_json"])
        if not self._role_capability_ok(scope, new, role, slot_id):
            raise err(422, "CAPABILITY_UNVERIFIED", "the new tool or model is not verified for this access",
                      tool=after["tool"], model=after["model"], access=self._role_access(scope, role))
        c.execute("UPDATE delegations SET roles_json=? WHERE id=?", (json.dumps(new, ensure_ascii=False), did))
        self._event(did, "role_rebound", {"role": role, "slot_id": slot_id, "label": target.get("label", role),
                                          "from": before, "to": after})
        return True

    def rebind(self, actor, did, body):
        """Change one role's tool and model on a delegation that is already
        approved, e.g. when its account ran out of quota. Calls already made keep
        the tool and model they recorded."""
        def run():
            c = self.conn
            row = self._row(did)
            self._check_revision(row, body)
            if not self._can_rebind(row):
                raise err(409, "STATE_NOT_ALLOWED", "roles cannot be changed now")
            if not self._rebind(did, body.get("role"), body.get("slot_id"), body.get("binding")):
                raise policy.invalid("nothing to change", field="binding")
            c.execute("UPDATE delegations SET revision=revision+1 WHERE id=?", (did,))
            spawns = []
            if row["status"] == "running":
                spawns = self._schedule(did)                 # a task waiting on capability may now start
            elif row["status"] == "needs_attention" and row["reason"] in ("capability", "budget"):
                if self._schedule(did, dry_check=True):
                    c.execute("UPDATE delegations SET reason=NULL WHERE id=?", (did,))
                    self._set_status(did, "running", bump=False)
                    spawns = self._schedule(did)
            return 200, self.snapshot(did), did, spawns
        return self.command(actor, body.pop("_key", None), "rebind", did, body, run)

    def rename(self, actor, did, body):
        """Set the display title. The goal itself never changes, and neither does
        the revision: a title is not part of what was approved. An empty title
        goes back to the one derived from the goal. Allowed in every state."""
        def run():
            title = body.get("title")
            if not isinstance(title, str):
                raise policy.invalid("title must be a string", field="title")
            title = " ".join(title.split())
            if len(title) > TITLE_MAX:
                raise policy.invalid("title is too long", field="title", max=TITLE_MAX)
            row = self._row(did)
            scope = json.loads(row["scope_json"])
            scope.pop("title", None)
            if title:
                scope["title"] = title
            self.conn.execute("UPDATE delegations SET scope_json=? WHERE id=?",
                              (json.dumps(scope, ensure_ascii=False), did))
            return 200, self.snapshot(did), did
        return self.command(actor, body.pop("_key", None), "rename", did, body, run)

    @staticmethod
    def _can_rebind(row):
        if row["status"] == "failed":
            return row["phase"] == "synthesis"
        if row["status"] == "needs_attention" and row["phase"] == "synthesis":
            return True                     # the Synthesizer lost its capability or cannot be paid for
        return row["status"] in ("running", "needs_attention", "interrupted") and row["phase"] == "execution"

    def decide(self, actor, did, tid, body):
        """Answer the question a task asked (R06) and run the task again with the answer.
        Everything ``retry`` checks applies: the new attempt is a new, budgeted call."""
        return self.retry(actor, did, tid, body, _decide=True)

    @staticmethod
    def _open_decision(scope, task):
        """The question this task is waiting on, or None."""
        rounds = (scope.get("decisions") or {}).get(task["id"], [])
        if task["status"] == "failed" and task["reason"] == "needs_decision" and rounds \
                and rounds[-1]["answer"] is None and rounds[-1]["attempt"] == task["attempt"]:
            return rounds[-1]
        return None

    def retry(self, actor, did, tid, body, _decide=False):
        """Single-task retry. It also restores scheduling for the whole
        delegation (D2); other confirmation-pending items keep their flag.
        An optional ``binding`` moves the task's slot to another tool and model
        in the same transaction, so a refused change leaves the task untouched."""
        def run():
            c = self.conn
            row = self._row(did)
            self._check_revision(row, body)
            t = c.execute("SELECT * FROM delegate_tasks WHERE delegation_id=? AND id=?", (did, tid)).fetchone()
            if t is None:
                raise err(404, "NOT_FOUND", "no such task")
            status = row["status"]
            takeover = status == "interrupted" and row["phase"] == "execution"
            eligible = t["status"] == "failed" or (t["status"] == "pending" and t["resume_approval_required"])
            if not (status in ("running", "needs_attention") or takeover) or not eligible:
                raise err(409, "STATE_NOT_ALLOWED", "this task cannot be retried now")
            if body.get("attempt") != t["attempt"]:
                raise err(409, "REVISION_CONFLICT", "task has a newer attempt", attempt=t["attempt"])
            if body.get("binding") is not None:
                self._rebind(did, "Subagents", t["slot_id"], body["binding"])
                row = self._row(did)
            snapshot = json.loads(row["roles_json"])
            scope = json.loads(row["scope_json"])
            if _decide:
                entry = self._open_decision(scope, t)
                if entry is None:
                    raise err(409, "STATE_NOT_ALLOWED", "this task is not waiting for a decision")
                option, note = body.get("option"), body.get("note")
                if isinstance(option, bool) or not isinstance(option, int) or not 0 <= option < len(entry["options"]):
                    raise policy.invalid("option must be the index of one of the offered options", field="option")
                if note is not None and (not isinstance(note, str)
                                         or len(note.encode("utf-8")) > prompts.DECISION_NOTE_BYTES_MAX):
                    raise policy.invalid("note is at most %d bytes" % prompts.DECISION_NOTE_BYTES_MAX, field="note")
                note = (note or "").strip()
            # Refused before anything changes: answering 200 and then dropping straight back to
            # needs_attention tells the user a call is coming that never does.
            if scope.get("view_compromised") or not self._role_capability_ok(
                    scope, snapshot, "Subagents", t["slot_id"]):
                self._refuse("capability")
            blocked = self._can_claim(row, snapshot, "execute", self._task_cost(snapshot, t))
            if blocked in ("budget", "scarce_budget"):
                self._refuse(blocked)                        # the task and the delegation stay as they are
            if takeover:
                c.execute("UPDATE delegations SET epoch=epoch+1 WHERE id=?", (did,))
            if _decide:                                      # recorded only once the new call is certain
                entry.update(answer=entry["options"][option], option=option, answered_by=actor,
                             answered_at=self.clock(), **({"note": note} if note else {}))
                c.execute("UPDATE delegations SET scope_json=? WHERE id=?",
                          (json.dumps(scope, ensure_ascii=False), did))
            c.execute("UPDATE delegate_tasks SET status='pending', resume_approval_required=0, reason=NULL "
                      "WHERE delegation_id=? AND id=?", (did, tid))
            self._event(did, "task_status", {"task_id": tid, "status": "pending", "retry": True,
                                             **({"decision": {"attempt": entry["attempt"], "option": option}}
                                                if _decide else {})})
            all_tasks = [dict(x) for x in c.execute(
                "SELECT * FROM delegate_tasks WHERE delegation_id=? ORDER BY idx", (did,)).fetchall()]
            by_id = {x["id"]: x for x in all_tasks}
            also = []
            for x in all_tasks:
                if x["id"] == tid or x["status"] != "pending" or x["attempt"] != 0 or x["resume_approval_required"]:
                    continue
                deps = json.loads(x["spec_json"])["depends_on"]
                if all(by_id[d]["status"] == "done" and by_id[d]["verdict"] in USABLE for d in deps):
                    also.append(x["id"])
            c.execute("UPDATE delegations SET reason=NULL WHERE id=?", (did,))
            if status == "running":
                c.execute("UPDATE delegations SET revision=revision+1 WHERE id=?", (did,))
                spawns = self._schedule(did)
            else:
                self._set_status(did, "running", bump=False)
                spawns = self._schedule(did)
                c.execute("UPDATE delegations SET revision=revision+1 WHERE id=?", (did,))
            snap = self.snapshot(did)
            snap["retry"] = {"task_id": tid, "also_dispatching": also, "expected_calls": 1 + len(also)}
            return 200, snap, did, spawns
        return self.command(actor, body.pop("_key", None), "decide" if _decide else "retry", did,
                            dict(body, task=tid), run)

    # ------------------------------------------------------------ early synthesis and endings
    def synthesize(self, actor, did, body):
        def run():
            c = self.conn
            row = self._row(did)
            self._check_revision(row, body)
            status = row["status"]
            if status == "draining":
                return 200, self.snapshot(did), did, []
            takeover = status == "interrupted" and row["phase"] == "execution"
            if not (status in ("running", "needs_attention") or takeover):
                raise err(409, "STATE_NOT_ALLOWED", "early synthesis is not available now")
            if status != "running" and not self._usable(did):
                raise err(422, "NO_USABLE_RESULT", "there is no released result to report")
            if takeover:
                c.execute("UPDATE delegations SET epoch=epoch+1 WHERE id=?", (did,))
            c.execute("UPDATE delegations SET intent='drain', reason=NULL WHERE id=?", (did,))
            self._set_status(did, "draining")
            stops = self._stop_calls(did)
            spawns = list(stops) + list(self._settle_drain(did) or [])
            return 200, self.snapshot(did), did, spawns
        return self.command(actor, body.pop("_key", None), "synthesize", did, body, run)

    def _settle_drain(self, did):
        """Freeze table of §5.2, applied once nothing is in flight."""
        if self._active_count(did) or self._row(did)["status"] != "draining":
            return []
        c = self.conn
        c.execute("UPDATE delegate_attempts SET state='canceled', ended_at=? WHERE delegation_id=? "
                  "AND state IN ('claimed','running')", (self.clock(), did))
        c.execute("UPDATE delegate_tasks SET status='skipped', verdict=NULL, resume_approval_required=0, "
                  "reason='early_synthesis' WHERE delegation_id=? AND status IN ('pending','blocked','running')",
                  (did,))
        self._event(did, "phase", {"audit": "intent drain completed"})
        c.execute("UPDATE delegations SET intent=NULL WHERE id=?", (did,))
        if not self._usable(did):
            self._fail(did, "execution", "NO_USABLE_RESULT")
            return []
        nxt = self._start_synthesis(did)
        return [nxt] if nxt else []

    def finish_failed(self, actor, did, body):
        def run():
            c = self.conn
            row = self._row(did)
            self._check_revision(row, body)
            if row["status"] != "needs_attention" or self._usable(did) or self._active_count(did):
                raise err(409, "STATE_NOT_ALLOWED", "only a stuck delegation with no result can be closed")
            c.execute("UPDATE delegate_tasks SET resume_approval_required=0 WHERE delegation_id=?", (did,))
            self._fail(did, "execution", "FINISHED_FAILED")
            return 200, self.snapshot(did), did, []
        return self.command(actor, body.pop("_key", None), "finish_failed", did, body, run)

    def retry_synthesis(self, actor, did, body):
        def run():
            row = self._row(did)
            self._check_revision(row, body)
            if row["status"] != "failed" or row["phase"] != "synthesis" or not row["frozen_inputs_json"]:
                raise err(409, "STATE_NOT_ALLOWED", "only a failed synthesis can be retried")
            expected_digest = policy.digest(json.loads(row["frozen_inputs_json"]))
            provided_digest = body.get("frozen_inputs_digest")
            if not isinstance(provided_digest, str) or not provided_digest:
                raise err(400, "BAD_REQUEST", "frozen_inputs_digest is required")
            if provided_digest != expected_digest:
                raise err(409, "REVISION_CONFLICT", "frozen inputs digest mismatch")
            if body.get("binding") is not None:
                self._rebind(did, "Synthesizer", None, body["binding"])
                row = self._row(did)
            snapshot = json.loads(row["roles_json"])
            scope = json.loads(row["scope_json"])
            if not self._role_capability_ok(scope, snapshot, "Synthesizer"):
                self._refuse("capability")
            blocked = self._can_claim(row, snapshot, "synthesize", snapshot["Synthesizer"]["cost_class"])
            if blocked in ("budget", "scarce_budget"):
                self._refuse(blocked)
            self._set_status(did, "synthesizing", error_json=None)
            inv = self._claim(did, "Synthesizer", "synthesize")
            return 200, self.snapshot(did), did, ([inv] if inv else [])
        return self.command(actor, body.pop("_key", None), "retry_synthesis", did, body, run)

    def budget(self, actor, did, body):
        """Limits only go up. A raise makes an open draft's digest stale."""
        def run():
            c = self.conn
            row = self._row(did)
            self._check_revision(row, body)
            ok = row["status"] in ("awaiting_approval", "running", "needs_attention", "interrupted") or (
                row["status"] == "failed" and row["phase"] == "synthesis")
            if not ok:
                raise err(409, "STATE_NOT_ALLOWED", "budget cannot be changed now")
            new = {}
            for name in ("call_limit", "scarce_limit"):
                value = body.get(name, row[name])
                if isinstance(value, bool) or not isinstance(value, int) or value < row[name]:
                    raise policy.invalid("%s can only be raised" % name, field=name)
                new[name] = value
            if new["call_limit"] == row["call_limit"] and new["scarce_limit"] == row["scarce_limit"]:
                raise policy.invalid("nothing to raise", field="call_limit")
            policy.validate_limits(new["call_limit"], new["scarce_limit"], json.loads(row["roles_json"]))
            c.execute("UPDATE delegations SET call_limit=?, scarce_limit=?, revision=revision+1 WHERE id=?",
                      (new["call_limit"], new["scarce_limit"], did))
            self._budget_event(did)
            spawns = []
            if row["status"] == "needs_attention":
                if self._schedule(did, dry_check=True):
                    c.execute("UPDATE delegations SET reason=NULL WHERE id=?", (did,))
                    self._set_status(did, "running", bump=False)
                    spawns = self._schedule(did)
            return 200, self.snapshot(did), did, spawns
        return self.command(actor, body.pop("_key", None), "budget", did, body, run)

    def status(self, did):
        """Just the status. The event stream asks this on every idle round; building
        the whole snapshot there held the lock four times a second per open page."""
        with self.lock:
            return self._row(did)["status"]

    def events_after(self, did, seq, limit=500):
        with self.lock:
            last = self._row(did)["last_seq"]
            rows = self.conn.execute(
                "SELECT seq, epoch, kind, payload_json FROM delegate_events WHERE delegation_id=? AND seq>? "
                "ORDER BY seq LIMIT ?", (did, seq, limit)).fetchall()
            return last, [dict(r) for r in rows]

    # ------------------------------------------------------------ views
    def snapshot(self, did):
        with self.lock:
            row = self._row(did)
            c = self.conn
            plan_row = (self._draft(did) or c.execute(
                "SELECT * FROM delegate_plans WHERE delegation_id=? AND state='approved'", (did,)).fetchone())
            plan = None
            if plan_row:
                body = json.loads(plan_row["body_json"])
                n = len(body["tasks"])
                plan = {"version": plan_row["version"], "state": plan_row["state"],
                        "digest": plan_row["digest"], "pattern": plan_row["pattern"],
                        "review_mode": plan_row["review_mode"], "body": body,
                        "limits": json.loads(plan_row["scope_json"]),
                        "estimate": policy.estimate(n, repairs=0),
                        "materials": {t["id"]: self._task_materials(json.loads(row["scope_json"]), t)
                                      for t in body["tasks"]},
                        "shape": policy.detect_shape(body["tasks"]) if plan_row["pattern"] == "auto" else None}
            raw_tasks = c.execute("SELECT * FROM delegate_tasks WHERE delegation_id=? ORDER BY idx",
                                  (did,)).fetchall()
            by_id = {t["id"]: t for t in raw_tasks}
            tasks = []
            roles_snapshot = json.loads(row["roles_json"])
            labels = {s["slot_id"]: s["label"] for s in roles_snapshot["Subagents"]}
            for t in raw_tasks:
                spec = json.loads(t["spec_json"])
                waiting_on = []
                if t["status"] == "pending" and t["reason"] == "dependency":
                    waiting_on = [d for d in spec["depends_on"]
                                  if by_id[d]["status"] != "done" or by_id[d]["verdict"] not in USABLE]
                tasks.append({"id": t["id"], "title": spec["title"], "slot_id": t["slot_id"],
                              "slot_label": labels.get(t["slot_id"], t["slot_id"]),
                              "depends_on": spec["depends_on"], "status": t["status"], "verdict": t["verdict"],
                              "attempt": t["attempt"], "blockers": json.loads(t["blockers_json"]),
                              "wait": t["reason"] if t["status"] in ("pending", "blocked") else None,
                              "waiting_on": waiting_on,
                              "reason": t["reason"] if t["status"] == "failed" else None})
            status = row["status"]
            usable = self._usable(did)
            flagged = bool(self._flagged(did))
            cap_waiting = bool(self._cap_waiting(did))
            execution = row["phase"] == "execution"
            resume = ["resume"] if self._resumable(row, flagged, cap_waiting) else []
            actions = {
                "planning": ["interrupt", "cancel"],
                "awaiting_approval": ["plan_preview", "approve", "reject", "cancel", "budget"],
                "running": resume + ["interrupt", "synthesize", "cancel", "budget"],
                "needs_attention": resume
                                   + (["synthesize"] if usable else ["finish_failed"])
                                   + ["cancel", "budget"],
                "synthesizing": ["interrupt", "cancel"],
                "stopping": ["cancel"], "draining": ["cancel"],
                "interrupted": resume + (["synthesize"] if execution and usable else []) + ["cancel", "budget"],
                "failed": ["retry_synthesis", "budget"] if row["phase"] == "synthesis" else [],
            }.get(status, [])
            if self._can_rebind(row):
                actions = actions + ["rebind"]
            actions = actions + ["rename", "clone"] + (["delete"] if status in TERMINAL else [])
            can_retry = status in ("running", "needs_attention") or (status == "interrupted" and execution)
            asked_scope = json.loads(row["scope_json"])
            for t, raw in zip(tasks, raw_tasks):
                t["needs_confirmation"] = bool(raw["resume_approval_required"])
                t["allowed_actions"] = ["retry"] if can_retry and (
                    raw["status"] == "failed" or raw["resume_approval_required"]) else []
                waiting = self._open_decision(asked_scope, raw)
                if waiting:                                  # R06: shown even when it cannot be answered right now
                    t["decision"] = {"attempt": waiting["attempt"], "question": waiting["question"],
                                     "options": waiting["options"], "summary": waiting["summary"]}
                    if t["allowed_actions"]:
                        t["allowed_actions"] = ["decide", "retry"]
            frozen_obj = json.loads(row["frozen_inputs_json"]) if row["frozen_inputs_json"] else None
            in_flight = {(r["role"], r["slot_id"]) for r in c.execute(
                "SELECT role, slot_id FROM delegate_invocations WHERE delegation_id=? AND state IN "
                "('reserved','starting','running','collecting','unknown')", (did,)).fetchall()}
            roles = []                                        # what each role is bound to right now
            for path, cfg in policy.iter_roles(roles_snapshot):
                role = "Subagents" if path.startswith("Subagents") else path
                roles.append({"path": path, "role": role, "slot_id": cfg.get("slot_id"),
                              "label": cfg.get("label", path), "tool": cfg["tool"], "model": cfg["model"],
                              "effort": cfg["effort"], "cost_class": cfg["cost_class"],
                              "allowed_actions": ["rebind"] if (
                                  "rebind" in actions and role in REBINDABLE
                                  and (role, cfg.get("slot_id")) not in in_flight) else []})
            return {
                "id": did, "goal": row["goal"], "title": display_title(row["goal"], row["scope_json"]),
                "title_custom": bool(json.loads(row["scope_json"]).get("title")), "status": status, "phase": row["phase"],
                "outcome": row["outcome"], "intent": row["intent"], "reason": row["reason"],
                "pattern": row["pattern"], "effective_pattern": plan["pattern"] if plan else row["pattern"],
                "revision": row["revision"], "epoch": row["epoch"], "plan_version": row["plan_version"],
                "error": json.loads(row["error_json"]) if row["error_json"] else None,
                "budget": {k: row[k] for k in ("call_limit", "used", "reserved", "scarce_limit",
                                               "scarce_used", "scarce_reserved")},
                "concurrency": {"active": self._active_count(), "limit": MAX_ACTIVE},
                "plan": plan, "tasks": tasks, "roles": roles, "final_artifact_id": row["final_artifact_id"],
                "frozen_inputs_digest": policy.digest(frozen_obj) if frozen_obj is not None else None,
                "usable_results": usable,
                "unknown_calls": [dict(r) for r in c.execute(
                    "SELECT id, epoch, role, task_id FROM delegate_invocations WHERE delegation_id=? "
                    "AND state='unknown'", (did,)).fetchall()],
                "gaps": frozen_obj["gaps"] if frozen_obj else [],
                "cursor": "%s:%d" % (self.boot_id, row["last_seq"]), "allowed_actions": actions,
            }

    def artifact(self, did, aid, start=0, end=None):
        if start < 0 or (end is not None and end < start):
            raise err(400, "BAD_REQUEST", "invalid byte range")
        with self.lock:
            row = self.conn.execute("SELECT * FROM delegate_artifacts WHERE delegation_id=? AND id=?",
                                    (did, aid)).fetchone()
            if row is None:
                raise err(404, "NOT_FOUND", "no such artifact")
            if row["purged_at"] is not None:
                raise err(410, "ARTIFACT_PURGED", "artifact was purged")
            try:
                data = self._read_artifact(did, row)
            except ValueError as exc:
                raise err(500, "ARTIFACT_CORRUPT", str(exc))
            limit = row["published_bytes"]
            start = min(start, limit)
            end = limit if end is None else min(end, limit)
            return {"id": aid, "kind": row["kind"], "sha256": row["sha256"], "bytes": limit,
                    "start": start, "end": end,
                    "text": data[start:end].decode("utf-8", "replace")}

    # ------------------------------------------------------------ takeover and shutdown
    def _reconcile_ledgers(self):
        """Verify total and scarce ledgers against invocation rows before dispatch (§7, §7.1)."""
        c = self.conn
        for d in c.execute("SELECT id, used, reserved, scarce_used, scarce_reserved FROM delegations").fetchall():
            did = d["id"]
            used = c.execute(
                "SELECT COUNT(*) FROM delegate_invocations WHERE delegation_id=? "
                "AND launch_state IN ('started','uncertain')", (did,)).fetchone()[0]
            reserved = c.execute(
                "SELECT COUNT(*) FROM delegate_invocations WHERE delegation_id=? "
                "AND state IN ('reserved','starting')", (did,)).fetchone()[0]
            s_used = c.execute(
                "SELECT COUNT(*) FROM delegate_invocations WHERE delegation_id=? "
                "AND cost_class='scarce' AND launch_state IN ('started','uncertain')", (did,)).fetchone()[0]
            s_reserved = c.execute(
                "SELECT COUNT(*) FROM delegate_invocations WHERE delegation_id=? "
                "AND cost_class='scarce' AND state IN ('reserved','starting')", (did,)).fetchone()[0]
            if (d["used"], d["reserved"], d["scarce_used"], d["scarce_reserved"]) != (
                    used, reserved, s_used, s_reserved):
                raise StoreError("ledger mismatch on delegation %s" % did)

    def recover(self):
        """Takeover after a restart (§5.1, §7, §8.4): verify process exit evidence,
        reconcile both ledgers, keep unconfirmed exits isolated as ``unknown`` and
        never re-send calls automatically."""
        cleanup_dirs = []
        spawns = []
        with self.tx() as c:
            rows = c.execute("SELECT * FROM delegate_invocations WHERE state IN ('starting','running',"
                             "'collecting')").fetchall()
            for inv in rows:
                did = inv["delegation_id"]
                drow = self._row(did)
                dstatus = drow["status"]
                call_dir = Path(drow["run_dir"]) / "calls" / inv["id"]
                scarce = 1 if inv["cost_class"] == "scarce" else 0
                if inv["launch_state"] == "pending":            # never permitted: release & roll back task
                    self._release(inv["id"])
                    if inv["task_id"]:
                        c.execute("UPDATE delegate_attempts SET state='canceled', ended_at=? WHERE delegation_id=? "
                                  "AND task_id=? AND attempt=? AND state IN ('claimed','running')",
                                  (self.clock(), did, inv["task_id"], inv["attempt"]))
                        c.execute("UPDATE delegate_tasks SET status='pending', reason=NULL "
                                  "WHERE delegation_id=? AND id=? AND status='running'", (did, inv["task_id"]))
                    cleanup_dirs.append((inv["tool"], call_dir))
                    continue
                identity = json.loads(inv["process_identity_json"] or "{}")
                if inv["launch_state"] == "permitted":
                    ev = exit_evidence(call_dir, identity, allow_missing_lock=True)
                    if ev["same_boot"] and ev["ok"]:
                        # Same host boot & lock free before ``started``: target never exec'd (V63 case 1).
                        self._release(inv["id"])
                        if inv["task_id"]:
                            c.execute("UPDATE delegate_attempts SET state='canceled', ended_at=? WHERE delegation_id=? "
                                      "AND task_id=? AND attempt=? AND state IN ('claimed','running')",
                                      (self.clock(), did, inv["task_id"], inv["attempt"]))
                            c.execute("UPDATE delegate_tasks SET status='pending', reason=NULL "
                                      "WHERE delegation_id=? AND id=? AND status='running'", (did, inv["task_id"]))
                        cleanup_dirs.append((inv["tool"], call_dir))
                        continue
                    # Rebooted or lock still held / evidence insufficient: conservatively count as uncertain.
                    c.execute("UPDATE delegations SET reserved=reserved-1, used=used+1, "
                              "scarce_reserved=scarce_reserved-?, scarce_used=scarce_used+? WHERE id=?",
                              (scarce, scarce, did))
                    if ev["ok"]:
                        c.execute("UPDATE delegate_invocations SET state='interrupted', launch_state='uncertain', "
                                  "ended_at=? WHERE id=?", (self.clock(), inv["id"]))
                        cleanup_dirs.append((inv["tool"], call_dir))
                    else:
                        c.execute("UPDATE delegate_invocations SET state='unknown', launch_state='uncertain' "
                                  "WHERE id=?", (inv["id"],))
                        continue                                 # keep slot/task occupied until cleared
                else:
                    # launch_state == 'started': verify process tree is actually gone before releasing slot!
                    ev = exit_evidence(call_dir, identity, allow_missing_lock=False)
                    if not ev["ok"] and identity.get("pid") is not None:
                        c.execute("UPDATE delegate_invocations SET state='unknown' WHERE id=?", (inv["id"],))
                        continue
                    c.execute("UPDATE delegate_invocations SET state='interrupted', ended_at=? WHERE id=?",
                              (self.clock(), inv["id"]))
                    cleanup_dirs.append((inv["tool"], call_dir))
                if inv["task_id"]:
                    att_state = "canceled" if dstatus in ("draining", "canceling") else "interrupted"
                    c.execute("UPDATE delegate_attempts SET state=?, ended_at=? WHERE delegation_id=? "
                              "AND task_id=? AND attempt=? AND state IN ('claimed','running')",
                              (att_state, self.clock(), did, inv["task_id"], inv["attempt"]))
                    if dstatus not in ("draining", "canceling"):
                        c.execute("UPDATE delegate_tasks SET status='pending', resume_approval_required=1, "
                                  "reason='approval' WHERE delegation_id=? AND id=? AND status='running'",
                                  (did, inv["task_id"]))
            self._reconcile_ledgers()
            active = c.execute("SELECT id, status FROM delegations WHERE status IN ('planning','running',"
                               "'synthesizing','canceling','stopping','draining')").fetchall()
            for d in active:
                did = d["id"]
                if d["status"] == "canceling":
                    self._settle_cancel(did)
                elif d["status"] == "stopping":
                    self._settle_stop(did)
                elif d["status"] == "draining":      # the user already confirmed early synthesis
                    if self._active_count(did) == 0:
                        c.execute("UPDATE delegate_tasks SET resume_approval_required=0 WHERE delegation_id=?",
                                  (did,))
                        spawns += self._settle_drain(did)
                else:
                    c.execute("UPDATE delegations SET epoch=epoch+1, reason='restart' WHERE id=?", (did,))
                    if self._active_count(did) > 0:
                        # Unconfirmed (unknown) exits remain: hold in stopping until cleared (§5.1).
                        self._set_status(did, "stopping")
                    else:
                        self._set_status(did, "interrupted")
        for tool, call_dir in cleanup_dirs:
            adapter = self.adapters.get(tool)
            if adapter:
                _cleanup_call(adapter, call_dir)
        self._spawn_all(spawns)
        return {"interrupted": [d["id"] for d in active], "calls": len(rows)}

    def shutdown(self):
        with self.lock:
            self.closed = True
            launches = list(self.launches.values())
            threads = list(self.threads)
        for launch in launches:
            launch.terminate()
        for t in threads:
            t.join(timeout=5)
