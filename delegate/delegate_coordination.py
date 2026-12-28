"""Dynamic coordination (spec §3.5, §3.5.1, §7, §8.4). P2, behind its own switch.

On a few agreed kinds of event the Orchestrator is asked, once, what to do next. It only
proposes. Arena decides whether to ask at all, checks every proposed action against the
plan as it stands, and nothing that changes the plan takes effect without the user.

A *batch* is one such round: ``queued`` (registered, new executions held back while the
calls in flight finish), ``consulting`` (the one ``purpose=coordinate`` call is out),
then ``resolved``, ``awaiting_approval``, ``failed`` or ``discarded``. A batch that ends
without a call ever starting keeps a ``gate_digest`` of the conditions it was refused
under, so the same facts under the same conditions are not asked about in a loop.

Mixed into ``Engine``; every method here runs inside one of the engine's transactions.
"""
import json
import secrets

from . import delegate_policy as policy
from . import delegate_prompts as prompts
from .delegate_policy import PolicyError

OPEN = ("queued", "consulting", "awaiting_approval")
LIVE = ("starting", "running", "collecting", "unknown")
USABLE = ("passed", "not_reviewed")
KIND_ORDER = ("failure", "escalation", "checkpoint", "convergence")     # which one names a mixed batch
SETTLED = ("failed", "done", "canceled", "skipped")


def err(status, code, message, **details):
    return PolicyError(code, message, status=status, details=details)


def _cut(text, limit):
    data = (text or "").encode("utf-8")
    return text if len(data) <= limit else data[:limit].decode("utf-8", "ignore") + "…"


class Coordination:
    coordination = False                # set by Engine.__init__; off, nothing below is reached

    # ------------------------------------------------------------ reading
    def _coord_settings(self, did):
        """The ``coordination`` object of the plan in force, or the off form."""
        if not self.coordination:
            return policy.coordination_off()
        p = self.conn.execute("SELECT body_json FROM delegate_plans WHERE delegation_id=? AND state='approved'",
                              (did,)).fetchone()
        return (json.loads(p["body_json"]).get("coordination") if p else None) or policy.coordination_off()

    def _coord_open(self, did):
        """The one batch of this delegation that is not over, or None."""
        if not self.coordination:
            return None
        return self.conn.execute(
            "SELECT * FROM delegate_coordination WHERE delegation_id=? AND state IN ('queued','consulting',"
            "'awaiting_approval')", (did,)).fetchone()

    def _coord_closed(self, did):
        """Task commands are closed while a batch is open (§5.3): the plan may be about to change."""
        if self._coord_open(did) is not None:
            raise err(409, "STATE_NOT_ALLOWED", "a coordination round is open; wait for it or discard it")
        if self._hold(self._row(did)) is not None:
            raise err(409, "STATE_NOT_ALLOWED", "tasks are being added; preview them or withdraw the request first")

    def _coord_rounds(self, did):
        """Rounds used: coordinate calls that started or may have, plus one about to (§8.4)."""
        return self.conn.execute(
            "SELECT COUNT(*) FROM delegate_invocations WHERE delegation_id=? AND purpose='coordinate' AND "
            "(launch_state IN ('started','uncertain') OR state='starting')", (did,)).fetchone()[0]

    def _coord_tasks(self, did):
        return [dict(t) for t in self.conn.execute(
            "SELECT * FROM delegate_tasks WHERE delegation_id=? ORDER BY idx", (did,)).fetchall()]

    def _coord_proposals(self, did, trigger_id, states=None):
        rows = [dict(p) for p in self.conn.execute(
            "SELECT * FROM delegate_proposals WHERE delegation_id=? AND trigger_id=? ORDER BY created_at, rowid",
            (did, trigger_id)).fetchall()]
        return [p for p in rows if states is None or p["state"] in states]

    def _coord_appended(self, did):
        """Tasks added after the first approved version (§3.4: at most three per delegation)."""
        return self.conn.execute(
            "SELECT COUNT(*) FROM delegate_tasks WHERE delegation_id=? AND introduced_version > "
            "(SELECT MIN(introduced_version) FROM delegate_tasks WHERE delegation_id=?)", (did, did)).fetchone()[0]

    def _append_room(self, did, n_tasks=None):
        """``(allowed, limit, left)`` for the plan in force: one allowance that the rounds' proposals
        and the user's own additions both draw on (spec §3.4, M63-001). ``left`` also respects the
        task ceiling. The settings are read from the approved plan itself, whether or not this
        plan has coordination on."""
        p = self.conn.execute("SELECT body_json FROM delegate_plans WHERE delegation_id=? AND state='approved'",
                              (did,)).fetchone()
        body = json.loads(p["body_json"]) if p else {"tasks": []}
        allowed, limit = policy.append_allowance(body.get("coordination"))
        count = len(body["tasks"]) if n_tasks is None else n_tasks
        return allowed, limit, max(0, min(limit - self._coord_appended(did), policy.MAX_TASKS - count))

    # ------------------------------------------------------------ facts and their identity (§8.4)
    def _coord_entry(self, did, t):
        """``task:spec_version:attempt:review_seq``. Only reviews that started, or may have,
        count; so the same failure seen through another trigger is the same fact."""
        seq = self.conn.execute(
            "SELECT COUNT(*) FROM delegate_invocations WHERE delegation_id=? AND task_id=? AND attempt=? AND "
            "role='Coordinator' AND launch_state IN ('started','uncertain')",
            (did, t["id"], t["attempt"])).fetchone()[0]
        return "%s:%d:%d:%d" % (t["id"], t["spec_version"], t["attempt"], seq)

    def _coord_escalations(self, did, tasks):
        """Tasks whose newest verdict on their current attempt reports a problem with the plan."""
        out = {}
        for t in tasks:
            r = self.conn.execute(
                "SELECT result_json FROM delegate_invocations WHERE delegation_id=? AND task_id=? AND attempt=? "
                "AND role='Coordinator' AND result_json IS NOT NULL ORDER BY rowid DESC LIMIT 1",
                (did, t["id"], t["attempt"])).fetchone()
            note = json.loads(r["result_json"]).get("escalate") if r else None
            if note:
                out[t["id"]] = note
        return out

    def _coord_facts(self, did, tasks, settings, idle):
        """Every settled root cause that stands now, by entry. A task that waits for the
        user's answer is not one (§3.5.1); neither is a result that can simply be reviewed
        again, nor a task that waits for a confirmation, a budget or a slot. ``idle`` adds
        what only counts once nothing can run: the gaps a convergence is asked about."""
        facts = {}

        def add(t, kind, reason):
            fact = facts.setdefault(self._coord_entry(did, t), {
                "task_id": t["id"], "attempt": t["attempt"], "kinds": [], "reason": reason})
            if kind not in fact["kinds"]:
                fact["kinds"].append(kind)

        marks = set(settings["checkpoint_task_ids"])
        escalated = self._coord_escalations(did, tasks) if self.review else {}
        decisions = json.loads(self._row(did)["scope_json"]).get("decisions") or {}
        asked = {(tid, r["attempt"]) for tid, rounds in decisions.items() for r in rounds}
        for t in tasks:
            if (t["id"], t["attempt"]) in asked:
                # This attempt put a question to the user. Answered or not, skipped or canceled
                # since, it never enters an entry: what the user was asked is the user's (row 8).
                continue
            failed = t["status"] == "failed"
            refused = t["status"] == "done" and t["verdict"] == "unapproved"
            if failed or refused:
                add(t, "failure", t["reason"] or t["status"])
            if t["id"] in escalated:
                add(t, "escalation", "escalated")
            if t["id"] in marks and t["status"] == "done" and t["verdict"] in USABLE:
                add(t, "checkpoint", "released")
            if idle and (failed or refused or t["status"] in ("canceled", "skipped")):
                add(t, "convergence", t["reason"] or t["status"])
        return facts

    def _coord_consumed(self, did):
        """Entries nobody may be asked about again: those of a batch that is open, was decided,
        or spent a call (§8.4). A batch that ended without a call leaves its facts open."""
        out = set()
        for r in self.conn.execute(
                "SELECT cause_entries_json FROM delegate_coordination WHERE delegation_id=? AND (charged=1 OR "
                "state IN ('queued','consulting','awaiting_approval','resolved'))", (did,)).fetchall():
            out.update(json.loads(r[0]))
        return out

    def _coord_authorization(self, row):
        scope = json.loads(row["scope_json"])
        return policy.digest({"scope_hash": scope["scope_hash"], "preflight_digest": scope["preflight_digest"],
                              "roles": json.loads(row["roles_json"]), "read_mode": scope.get("read_mode", "copy"),
                              "review_mode": scope["review_mode"]})

    def _coord_task_facts(self, did, tasks):
        """What a round rests on, per task: state, attempt and the hash of its sealed result.
        Waiting reasons are left out; they change while nothing about the task does."""
        return [{"id": t["id"], "spec_version": t["spec_version"], "slot_id": t["slot_id"], "status": t["status"],
                 "verdict": t["verdict"], "attempt": t["attempt"],
                 "reason": t["reason"] if t["status"] in SETTLED else None,
                 "sha256": self._attempt_sha(did, t["id"], t["attempt"]) if t["attempt"] else None} for t in tasks]

    def _coord_digest(self, did, row, entries, tasks=None):
        """``snapshot_digest``: the immutable business facts only. No epoch and no limit goes
        in, so a raised budget never expires a pending suggestion (§3.5 step 2, §9)."""
        tasks = self._coord_tasks(did) if tasks is None else tasks
        return policy.digest({"plan_version": row["plan_version"], "entries": sorted(entries),
                              "tasks": self._coord_task_facts(did, tasks),
                              "authorization": self._coord_authorization(row)})

    # ------------------------------------------------------------ budget of an optional call (§7, §7.1)
    def _coord_remaining_base(self, did, tasks, snapshot):
        """``remaining_viable_base`` and its scarce part: what the base path still has to
        claim. A coordination call is optional and must leave room for all of it."""
        by_id = {t["id"]: t for t in tasks}
        deps = {t["id"]: json.loads(t["spec_json"])["depends_on"] for t in tasks}
        slots = {s["slot_id"]: s for s in snapshot["Subagents"]}
        review_scarce = 1 if snapshot["Coordinator"]["cost_class"] == "scarce" else 0
        memo = {}

        def behind_a_stop(tid):             # an upstream task waits for the user to confirm it
            if tid not in memo:
                memo[tid] = False           # a plan has no cycle; this only guards the recursion
                memo[tid] = any(by_id[d]["resume_approval_required"] or behind_a_stop(d) for d in deps[tid])
            return memo[tid]

        total = scarce = 0
        for t in tasks:
            run_scarce = 1 if slots[t["slot_id"]]["cost_class"] == "scarce" else 0
            viable = (t["status"] == "pending" and not t["resume_approval_required"]
                      and not behind_a_stop(t["id"])) or t["status"] == "redo"
            if viable:
                total += 1 + t["must_review"]
                scarce += run_scarce + (review_scarce if t["must_review"] else 0)
            elif t["status"] == "awaiting_review" and t["must_review"] and not self._coord_review_held(did, t):
                total += 1
                scarce += review_scarce
        return total, scarce

    def _coord_review_held(self, did, t):
        """Whether the first review of this attempt is still reserved for it (§7)."""
        return self.conn.execute(
            "SELECT 1 FROM delegate_invocations WHERE delegation_id=? AND task_id=? AND attempt=? AND "
            "role='Coordinator' AND state='reserved'", (did, t["id"], t["attempt"])).fetchone() is not None

    def _coord_gate(self, did, row, tasks, settings, entries, kinds):
        """Whether a round may be opened for these facts, and a digest of everything that
        answer rests on (§8.4). Returns ``(reason it may not, gate_digest)``."""
        snapshot, scope = json.loads(row["roles_json"]), json.loads(row["scope_json"])
        orch = snapshot["Orchestrator"]
        left = settings["max_rounds"] - self._coord_rounds(did)
        capable = self._role_capability_ok(scope, snapshot, "Orchestrator")
        base, scarce_base = self._coord_remaining_base(did, tasks, snapshot)
        hold = self._synth_hold(row, "coordinate")
        fits = row["used"] + row["reserved"] + 1 + hold + base <= row["call_limit"]
        scarce_fits = True
        if orch["cost_class"] == "scarce":
            scarce_hold = hold if snapshot["Synthesizer"]["cost_class"] == "scarce" else 0
            scarce_fits = (row["scarce_used"] + row["scarce_reserved"] + 1 + scarce_hold + scarce_base
                           <= row["scarce_limit"])
        unknown = sorted(r["id"] for r in self.conn.execute(
            "SELECT id FROM delegate_invocations WHERE delegation_id=? AND state='unknown'", (did,)).fetchall())
        adapter = self.adapters.get(orch["tool"])
        # A first review that was reserved with its execution has to finish before anyone is
        # asked (§3.5 step 1). If the Coordinator cannot be called, the round cannot wind down.
        stuck = []
        if self.review and not self._role_capability_ok(scope, snapshot, "Coordinator"):
            stuck = sorted(t["id"] for t in tasks if t["status"] == "awaiting_review"
                           and self._coord_review_held(did, t))
        # Once the shared view failed its check nothing of this delegation is sent anywhere any
        # more (§6.3.0). That holds for a round that was already winding down, too.
        altered = bool(scope.get("view_compromised"))
        reason = ("view_compromised" if altered
                  else "trigger_disabled" if not any(k in settings["triggers"] for k in kinds)
                  else "rounds_exhausted" if left <= 0 else "capability" if not capable
                  else "budget" if not fits else "scarce_budget" if not scarce_fits
                  else "exit_unconfirmed" if unknown else "review_blocked" if stuck else None)
        gate = policy.digest({
            "entries": sorted(entries), "call_limit": row["call_limit"], "scarce_limit": row["scarce_limit"],
            "capability": {"ok": capable, "fingerprint": self._fingerprint(adapter) if adapter else None},
            "authorization": self._coord_authorization(row), "settings": settings,
            "rounds_left": max(left, 0), "unknown": unknown, "review_blocked": stuck,
            "view_compromised": altered, "fits": fits, "scarce_fits": scarce_fits})
        return reason, gate

    # ------------------------------------------------------------ a batch: register, merge, end
    def _coord_event(self, did, trigger_id, **extra):
        b = self.conn.execute("SELECT * FROM delegate_coordination WHERE delegation_id=? AND trigger_id=?",
                              (did, trigger_id)).fetchone()
        settings = self._coord_settings(did)
        self._event(did, "coordination", {
            "trigger_id": trigger_id, "kind": b["trigger_kind"], "state": b["state"], "reason": b["reason"],
            "round": self._coord_rounds(did), "max_rounds": settings["max_rounds"],
            "plan_version": b["plan_version"], "snapshot_digest": b["snapshot_digest"],
            "invocation_id": b["invocation_id"], **extra})

    def _coord_register(self, did, kinds, facts, state, reason=None, gate=None):
        """Write one batch. It is named after the event that announces it (§3.5 step 1)."""
        row = self._row(did)
        settings = self._coord_settings(did)
        entries = sorted(facts)
        seq = row["last_seq"] + 1
        trigger_id = "evt-%d" % seq
        kind = next((k for k in KIND_ORDER if k in kinds and k in settings["triggers"]), kinds[0])
        now = self.clock()
        self._event(did, "coordination", {
            "trigger_id": trigger_id, "kind": kind, "state": state, "reason": reason,
            "round": self._coord_rounds(did), "max_rounds": settings["max_rounds"],
            "plan_version": row["plan_version"], "snapshot_digest": None, "invocation_id": None,
            "entries": entries})
        self.conn.execute(
            "INSERT INTO delegate_coordination(delegation_id,trigger_id,trigger_kind,cause_key,cause_entries_json,"
            "gate_digest,event_seq,plan_version,epoch,snapshot_json,state,reason,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, trigger_id, kind, policy.digest(entries), json.dumps(entries), gate, seq, row["plan_version"],
             row["epoch"], json.dumps({"kinds": kinds, "event_ids": [seq], "facts": facts}, ensure_ascii=False),
             state, reason, now, now))
        if state == "queued":               # the page learns at once that new work is held back
            self.conn.execute("UPDATE delegations SET revision=revision+1 WHERE id=?", (did,))
        return self._coord_open(did)

    def _coord_evaluate(self, did, tasks, idle, dry=False):
        """With no batch open: is there a fact nobody was asked about yet? If a round may be
        opened for it, register it and hold new work back; if not, leave dispatch alone and
        keep one record of why (§3.5 step 1). ``dry`` only answers whether a round would open."""
        settings = self._coord_settings(did)
        if not settings["enabled"]:
            return None
        row = self._row(did)
        if json.loads(row["scope_json"]).get("view_compromised"):
            return None
        facts = self._coord_facts(did, tasks, settings, idle)
        consumed = self._coord_consumed(did)
        fresh = {e: f for e, f in facts.items() if e not in consumed}
        if not fresh:
            return None
        kinds = [k for k in KIND_ORDER if any(k in f["kinds"] for f in fresh.values())]
        entries = sorted(fresh)
        reason, gate = self._coord_gate(did, row, tasks, settings, entries, kinds)
        if self.conn.execute("SELECT 1 FROM delegate_coordination WHERE delegation_id=? AND cause_key=? AND "
                             "gate_digest=?", (did, policy.digest(entries), gate)).fetchone():
            return None                     # asked under exactly these conditions before, and no call came of it
        if dry:
            return True if reason is None else None
        if reason is None:
            return self._coord_register(did, kinds, fresh, "queued")
        self._coord_register(did, kinds, fresh, "discarded", reason=reason, gate=gate)
        return None

    def _coord_merge(self, did, batch, tasks):
        """While the batch winds down, a new fact joins it instead of waiting for a round of
        its own (§3.5 step 1): one call is told about all of it."""
        settings = self._coord_settings(did)
        consumed = self._coord_consumed(did)            # the batch's own entries included
        extra = {e: f for e, f in self._coord_facts(did, tasks, settings, False).items() if e not in consumed}
        if not extra:
            return
        snap = json.loads(batch["snapshot_json"])
        snap["facts"].update(extra)
        snap["kinds"] = [k for k in KIND_ORDER if any(k in f["kinds"] for f in snap["facts"].values())]
        entries = sorted(snap["facts"])
        seq = self._row(did)["last_seq"] + 1
        snap["event_ids"].append(seq)
        self.conn.execute(
            "UPDATE delegate_coordination SET cause_key=?, cause_entries_json=?, snapshot_json=?, updated_at=? "
            "WHERE delegation_id=? AND trigger_id=?",
            (policy.digest(entries), json.dumps(entries), json.dumps(snap, ensure_ascii=False), self.clock(),
             did, batch["trigger_id"]))
        self._coord_event(did, batch["trigger_id"], merged=sorted(extra))

    def _coord_end(self, did, batch, state, reason, gate=None, **extra):
        """Close a batch. Suggestions nobody decided on go with it, and the delegation's
        revision moves on: a page opened before the round cannot act on what it showed."""
        c = self.conn
        c.execute("UPDATE delegate_coordination SET state=?, reason=?, gate_digest=?, updated_at=? "
                  "WHERE delegation_id=? AND trigger_id=?",
                  (state, reason, gate, self.clock(), did, batch["trigger_id"]))
        c.execute("UPDATE delegate_proposals SET state='discarded' WHERE delegation_id=? AND trigger_id=? AND "
                  "state IN ('queued','drafting')", (did, batch["trigger_id"]))
        c.execute("UPDATE delegations SET revision=revision+1 WHERE id=?", (did,))
        self._coord_event(did, batch["trigger_id"], **extra)

    STALLING_PATTERNS = ("handoff", "magentic")

    def _coord_stalled(self, did):
        """A handoff or magentic plan grows only through its rounds. When the latest round on
        the current plan version failed, carrying out what is left is not the whole job any
        more, so the report is the user's call and not the next automatic step. Adding a step
        by hand makes a new plan version and ends this."""
        if not self.coordination:
            return False
        c = self.conn
        plan = c.execute("SELECT pattern FROM delegate_plans WHERE delegation_id=? AND state='approved'",
                         (did,)).fetchone()
        if plan is None or plan["pattern"] not in self.STALLING_PATTERNS:
            return False
        last = c.execute("SELECT state, plan_version FROM delegate_coordination WHERE delegation_id=? "
                         "ORDER BY event_seq DESC LIMIT 1", (did,)).fetchone()
        return (last is not None and last["state"] == "failed"
                and last["plan_version"] == self._row(did)["plan_version"])

    def _coord_drop_draft(self, did, state):
        """The draft a pending suggestion was previewed into, if any (§3.5 step 5)."""
        if self._row(did)["plan_version"]:
            self.conn.execute("UPDATE delegate_plans SET state=? WHERE delegation_id=? AND state='draft'",
                              (state, did))

    def _coord_void(self, did, reason):
        """Cancel, stop and early synthesis come first (§3.5 step 5): whatever was pending is
        void. A call that already started stays charged, so its facts are not asked about again;
        a batch that had not got that far leaves no gate and may be registered again later."""
        batch = self._coord_open(did)
        if batch is None:
            return
        if batch["state"] == "awaiting_approval":
            self._coord_drop_draft(did, "rejected")
        self._coord_end(did, batch, "discarded", reason)

    def _coord_reconcile(self, did):
        """A batch left ``consulting`` with no call behind it: the call was released at a
        stop, or the service restarted. Nothing can answer it any more."""
        batch = self._coord_open(did)
        if batch is None or batch["state"] != "consulting":
            return
        inv = self.conn.execute("SELECT state, launch_state FROM delegate_invocations WHERE id=?",
                                (batch["invocation_id"],)).fetchone()
        if inv["state"] in LIVE:
            return
        if inv["launch_state"] in ("started", "uncertain"):
            self.conn.execute("UPDATE delegate_coordination SET charged=1 WHERE delegation_id=? AND trigger_id=?",
                              (did, batch["trigger_id"]))
            self._coord_end(did, batch, "failed", "call_" + inv["state"])
        else:
            self._coord_end(did, batch, "discarded", "call_not_started")

    def _coord_recover(self):
        """After a restart (§5.4). A suggestion that waits for the user stays as it is, with a
        new revision so a page from before the restart is refused. Everything else that was
        under way is void, and its facts are open again unless a call was spent on them."""
        if not self.coordination:
            return
        c = self.conn
        for b in c.execute("SELECT * FROM delegate_coordination WHERE state IN ('queued','consulting',"
                           "'awaiting_approval')").fetchall():
            did = b["delegation_id"]
            if b["state"] == "awaiting_approval":
                c.execute("UPDATE delegations SET revision=revision+1 WHERE id=?", (did,))
            elif b["state"] == "queued":
                self._coord_end(did, b, "discarded", "restart")
            else:
                inv = c.execute("SELECT state, launch_state FROM delegate_invocations WHERE id=?",
                                (b["invocation_id"],)).fetchone()
                spent = inv["launch_state"] in ("started", "uncertain")
                if spent:
                    c.execute("UPDATE delegate_coordination SET charged=1 WHERE delegation_id=? AND trigger_id=?",
                              (did, b["trigger_id"]))
                self._coord_end(did, b, "failed" if spent else "discarded", "restart")

    # ------------------------------------------------------------ the scheduler's side
    def _coord_step(self, did, tasks):
        """Called on every scheduling pass of a running delegation. Returns True while new
        executions and rework have to wait for an open batch."""
        self._coord_reconcile(did)
        batch = self._coord_open(did)
        if batch is None:
            batch = self._coord_evaluate(did, tasks, idle=False)
            if batch is None:
                return False
        if batch["state"] == "queued":
            unknown = self.conn.execute("SELECT COUNT(*) FROM delegate_invocations WHERE delegation_id=? AND "
                                        "state='unknown'", (did,)).fetchone()[0]
            if unknown:
                # §3.5 step 1: an exit that cannot be confirmed ends the round without a call,
                # at once, so the branches that do not depend on it go on.
                row, settings = self._row(did), self._coord_settings(did)
                entries = json.loads(batch["cause_entries_json"])
                gate = self._coord_gate(did, row, tasks, settings, entries,
                                        json.loads(batch["snapshot_json"])["kinds"])[1]
                self._coord_end(did, batch, "discarded", "exit_unconfirmed", gate=gate)
                return False
            self._coord_merge(did, batch, tasks)
        return True

    def _coord_idle(self, did, tasks):
        """Nothing is in flight and nothing can be dispatched, and something is missing: the
        one moment a ``convergence`` is asked about, before the user is (§3.5)."""
        return self._coord_evaluate(did, tasks, idle=True) is not None

    def _coord_consult(self, did):
        """The batch has wound down: check once more that the problem is still there and that
        the call may be made, fix what it rests on, and claim the one call (§3.5 steps 2, 3).
        Returns the calls to launch."""
        batch = self._coord_open(did)
        row, tasks, settings = self._row(did), self._coord_tasks(did), self._coord_settings(did)
        held = json.loads(batch["snapshot_json"])
        standing = self._coord_facts(did, tasks, settings, idle=True)
        entries = [e for e in json.loads(batch["cause_entries_json"]) if e in standing]
        reason, gate = self._coord_gate(did, row, tasks, settings, entries or json.loads(batch["cause_entries_json"]),
                                        held["kinds"])
        if not entries:
            reason = "resolved_itself"
        if reason:
            if entries:                                 # the gate was taken over what still stands
                self.conn.execute("UPDATE delegate_coordination SET cause_key=?, cause_entries_json=? WHERE "
                                  "delegation_id=? AND trigger_id=?",
                                  (policy.digest(entries), json.dumps(entries), did, batch["trigger_id"]))
            self._coord_end(did, batch, "discarded", reason, gate=gate)
            return self._schedule(did)                  # under the same conditions it is not registered again
        if self._active_count() >= self._coord_max_active():
            return []                                   # waits for a call slot like any other call
        inv = self._claim(did, "Orchestrator", "coordinate")
        if inv is None:
            return []                                   # refused at the last step: the batch stays queued
        facts = {e: held["facts"].get(e) or standing[e] for e in entries}
        digest = self._coord_digest(did, row, entries, tasks)
        snap = {"kinds": held["kinds"], "event_ids": held["event_ids"], "facts": facts, "entries": entries,
                "plan_version": row["plan_version"], "tasks": self._coord_task_facts(did, tasks),
                "authorization": self._coord_authorization(row),
                "envelope": self._coord_envelope(did, row, batch, tasks, settings, facts, held["kinds"], digest)}
        self.conn.execute(
            "UPDATE delegate_coordination SET state='consulting', invocation_id=?, snapshot_json=?, "
            "snapshot_digest=?, cause_key=?, cause_entries_json=?, epoch=?, updated_at=? WHERE delegation_id=? "
            "AND trigger_id=?",
            (inv, json.dumps(snap, ensure_ascii=False), digest, policy.digest(entries), json.dumps(entries),
             row["epoch"], self.clock(), did, batch["trigger_id"]))
        self._coord_event(did, batch["trigger_id"])
        return [inv]

    def _coord_envelope(self, did, row, batch, tasks, settings, facts, kinds, digest):
        """What the Orchestrator is shown: states, codes, and the summaries of released results.
        Nothing of a result that was not released, and of a task that waits for the user's
        answer only its id and attempt, never the question (§3.5.1 row 3)."""
        snapshot, scope = json.loads(row["roles_json"]), json.loads(row["scope_json"])
        asking = {t["id"] for t in tasks if self._open_decision(scope, t)}
        escalated = self._coord_escalations(did, tasks) if self.review else {}
        listed = []
        for t in tasks:
            spec = json.loads(t["spec_json"])
            item = {"id": t["id"], "title": spec["title"], "depends_on": spec["depends_on"],
                    "slot_id": t["slot_id"], "status": t["status"], "verdict": t["verdict"],
                    "attempt": t["attempt"], "reason": t["reason"] if t["status"] in SETTLED else None}
            if t["status"] == "done" and t["verdict"] in USABLE:
                a = self.conn.execute("SELECT summary FROM delegate_attempts WHERE delegation_id=? AND task_id=? "
                                      "AND attempt=?", (did, t["id"], t["accepted_attempt"])).fetchone()
                item["summary"] = _cut(a["summary"] if a else "", prompts.COORDINATE_SUMMARY_BYTES_MAX)
            listed.append(item)
        plan = self.conn.execute("SELECT pattern FROM delegate_plans WHERE delegation_id=? AND state='approved'",
                                 (did,)).fetchone()
        return {
            "trigger": {"id": batch["trigger_id"], "kinds": kinds,
                        "facts": [{"task_id": f["task_id"], "attempt": f["attempt"], "kinds": f["kinds"],
                                   "reason": f["reason"]} for _, f in sorted(facts.items())]},
            "plan_version": row["plan_version"], "snapshot_digest": digest, "pattern": plan["pattern"],
            "rounds": {"used": self._coord_rounds(did) - 1, "max": settings["max_rounds"]},
            "tasks": listed,
            "awaiting_user_decision": [{"task_id": t["id"], "attempt": t["attempt"]} for t in tasks
                                       if t["id"] in asking],
            "escalations": [{"task_id": tid, **note} for tid, note in sorted(escalated.items())],
            "slots": [{"slot_id": s["slot_id"], "label": s["label"], "tool": s["tool"],
                       "cost_class": s["cost_class"]} for s in snapshot["Subagents"]],
            "limits": {"tasks_max": policy.MAX_TASKS, "tasks_now": len(tasks),
                       "append_left": self._append_room(did, len(tasks))[2]}}

    # ------------------------------------------------------------ the call and its reply
    def _coord_charge(self, inv):
        """Same transaction as ``started`` or ``uncertain``: the round is spent (§8.4)."""
        if self.coordination and inv["purpose"] == "coordinate":
            self.conn.execute("UPDATE delegate_coordination SET charged=1 WHERE delegation_id=? AND invocation_id=?",
                              (inv["delegation_id"], inv["id"]))

    def _coord_batch_of(self, did, inv_id):
        return self.conn.execute("SELECT * FROM delegate_coordination WHERE delegation_id=? AND invocation_id=?",
                                 (did, inv_id)).fetchone()

    def _coord_call_unknown(self, did, inv):
        """A call's exit cannot be confirmed. If it is the round's own call, it keeps the
        Orchestrator's place until it is cleared but the round is over. If it is another call
        while a round winds down, that round ends without a call (§3.5 step 1). Either way the
        branches that do not need the held resource go on at once (§5.1)."""
        if not self.coordination:
            return
        if inv["purpose"] == "coordinate":
            self._coord_charge(inv)
            batch = self._coord_batch_of(did, inv["id"])
            if batch is not None and batch["state"] == "consulting":
                self._coord_end(did, batch, "failed", "exit_unconfirmed")
        elif self._coord_open(did) is None and self._hold(self._row(did)) is None:
            return                          # no round and no hold is waiting on this call
        if self._row(did)["status"] == "running":
            spawn = self._schedule(did)
            self._on_commit(lambda: self._spawn_all(spawn))

    def _coord_call_failed(self, did, inv, code):
        """The call ended without a usable reply. If it never started nothing was spent: the
        batch ends with a gate, and is not opened again while nothing changed (§8.4)."""
        batch = self._coord_batch_of(did, inv["id"])
        if batch is None or batch["state"] != "consulting":
            return
        cur = self.conn.execute("SELECT launch_state FROM delegate_invocations WHERE id=?", (inv["id"],)).fetchone()
        if cur["launch_state"] == "not_started":
            row, tasks, settings = self._row(did), self._coord_tasks(did), self._coord_settings(did)
            gate = self._coord_gate(did, row, tasks, settings, json.loads(batch["cause_entries_json"]),
                                    json.loads(batch["snapshot_json"])["kinds"])[1]
            self._coord_end(did, batch, "discarded", code, gate=gate)
        else:
            self._coord_end(did, batch, "failed", code)

    def _on_coordinate(self, row, inv, result):
        """The Orchestrator's reply to one round. It is advice: what it may change is decided
        here, action by action, and a change of plan only ever becomes a suggestion."""
        did = row["id"]
        c = self.conn
        batch = self._coord_batch_of(did, inv["id"])
        if batch is None or batch["state"] != "consulting" or row["status"] != "running":
            self._event(did, "coordination", {"trigger_id": batch["trigger_id"] if batch else None,
                                              "invocation_id": inv["id"], "audit": "late reply ignored"})
            return []
        try:
            proposal = prompts.parse_proposal(result["text"])
        except PolicyError as exc:
            self._coord_end(did, batch, "failed", "response_invalid", detail=str(exc))
            return []
        entries = json.loads(batch["cause_entries_json"])
        stale = ("stale_epoch" if inv["epoch"] != row["epoch"]
                 else "identity_mismatch" if (proposal["trigger_id"], proposal["plan_version"],
                                              proposal["snapshot_digest"]) != (
                     batch["trigger_id"], row["plan_version"], batch["snapshot_digest"])
                 else "snapshot_expired" if self._coord_digest(did, row, entries) != batch["snapshot_digest"]
                 else None)
        if stale:
            self._coord_end(did, batch, "failed", stale)
            return []
        accepted, refused = self._coord_check_actions(did, row, proposal["actions"])
        c.execute("UPDATE delegate_invocations SET result_json=? WHERE id=?",
                  (json.dumps({"reason": proposal["reason"], "actions": proposal["actions"], "refused": refused},
                              ensure_ascii=False), inv["id"]))
        if not accepted:
            self._coord_end(did, batch, "failed", "nothing_applicable", refused=refused)
            return []
        going_on = accepted[0]["kind"] == "continue"
        ids = []
        for action in accepted:
            pid = "S" + secrets.token_hex(6)
            ids.append(pid)
            c.execute(
                "INSERT INTO delegate_proposals(delegation_id,id,trigger_id,kind,body_json,state,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (did, pid, batch["trigger_id"], action["kind"], json.dumps(action, ensure_ascii=False),
                 "approved" if going_on else "queued", self.clock()))
        if going_on:                        # nothing changes: no approval, the plan goes on as it is
            self._coord_end(did, batch, "resolved", "continue", proposal_ids=ids)
            return []
        c.execute("UPDATE delegate_coordination SET state='awaiting_approval', updated_at=? WHERE delegation_id=? "
                  "AND trigger_id=?", (self.clock(), did, batch["trigger_id"]))
        self._set_status(did, "awaiting_approval")
        self._coord_event(did, batch["trigger_id"], proposal_ids=ids, refused=refused)
        return []

    # ------------------------------------------------------------ what a proposed action may do
    def _coord_check_actions(self, did, row, actions):
        """Each action against the plan and the tasks as they stand. Returns the actions that
        may be put to the user and, for the rest, why not."""
        tasks = self._coord_tasks(did)
        known = {t["id"] for t in tasks}
        appended = [a["task"] for a in actions if a["kind"] == "append"]
        accepted, refused, seen = [], [], set()
        for i, action in enumerate(actions):
            kind, why, detail = action["kind"], None, {}
            if kind == "finalize":
                if not self._usable(did):
                    why = "no_usable_result"
                elif any(g["task_id"] not in known for g in action["gaps"]):
                    why = "unknown_task"
            elif kind == "reassign":
                why = "duplicate" if action["task_id"] in seen else self._coord_reassign_refusal(did, row, tasks, action)
                seen.add(action["task_id"])
                detail = {"task_id": action["task_id"]}
            elif kind == "append":
                tid = action["task"].get("id")
                detail = {"task_id": tid if isinstance(tid, str) else None}
                if isinstance(tid, str) and ("+" + tid) in seen:
                    why = "duplicate"
                else:
                    others = [t for t in appended if t is not action["task"]]
                    why, more = self._coord_append_refusal(did, row, tasks, action["task"], others)
                    detail.update(more)
                seen.add("+" + str(tid))
            if why:
                refused.append({"index": i, "kind": kind, "reason": why, **detail})
            else:
                accepted.append(action)
        return accepted, refused

    def _coord_reassign_refusal(self, did, row, tasks, action):
        """§3.5: only a task nobody has claimed yet, to a slot that can do it, and without the
        material going anywhere it was not approved to go."""
        t = next((x for x in tasks if x["id"] == action["task_id"]), None)
        if t is None:
            return "unknown_task"
        if (t["status"] not in ("pending", "blocked") or t["attempt"] != 0 or action["expected_attempt"] != 0
                or t["resume_approval_required"]):
            return "task_started"
        if action["from_slot_id"] != t["slot_id"]:
            return "slot_mismatch"
        snapshot, scope = json.loads(row["roles_json"]), json.loads(row["scope_json"])
        slots = {s["slot_id"]: s for s in snapshot["Subagents"]}
        to = slots.get(action["to_slot_id"])
        if to is None:
            return "unknown_slot"
        if to["slot_id"] == t["slot_id"]:
            return "same_slot"
        was = slots[t["slot_id"]]
        if (to["tool"], to["cost_class"]) != (was["tool"], was["cost_class"]):
            return "recipient_changes"      # another provider or another billing tier is a new authorization
        if not self._role_capability_ok(scope, snapshot, "Subagents", to["slot_id"], json.loads(t["spec_json"])):
            return "capability"
        plan = self.conn.execute("SELECT pattern FROM delegate_plans WHERE delegation_id=? AND state='approved'",
                                 (did,)).fetchone()
        before = [x for x in tasks if x["idx"] < t["idx"]]
        if plan["pattern"] == "handoff" and before and max(before, key=lambda x: x["idx"])["slot_id"] == to["slot_id"]:
            return "handoff_same_slot"      # §3.6: not back to the slot that handed it over
        return None

    def _coord_append_refusal(self, did, row, tasks, task, others):
        if len(tasks) >= policy.MAX_TASKS:
            return "task_limit", {}
        allowed, limit, _ = self._append_room(did)
        if not allowed:
            return "append_off", {}
        if self._coord_appended(did) >= limit:
            return "append_limit", {}
        by_id = {t.get("id"): t for t in others if isinstance(t, dict) and isinstance(t.get("id"), str)}
        with_it, queue = [task], list(task.get("depends_on") or []) if isinstance(task.get("depends_on"), list) else []
        while queue:                        # the tasks of the same reply it leans on come with it
            dep = queue.pop()
            other = by_id.pop(dep, None) if isinstance(dep, str) else None
            if other is not None:
                with_it.append(other)
                if isinstance(other.get("depends_on"), list):
                    queue.extend(other["depends_on"])
        try:
            self._coord_new_plan(did, row, with_it, [])
        except PolicyError as exc:
            return "invalid", {"message": str(exc), "field": exc.details.get("field")}
        return None, {}

    def _coord_new_plan(self, did, row, new_tasks, reassigns, unreleased_ok=False):
        """The plan in force with these tasks added and these slots changed, validated as a
        whole by the rules every plan version has to meet (§3.4, §3.6). Returns the approved
        plan row, its body and the new normalized plan."""
        approved = self.conn.execute("SELECT * FROM delegate_plans WHERE delegation_id=? AND state='approved'",
                                     (did,)).fetchone()
        body = json.loads(approved["body_json"])
        snapshot, scope = json.loads(row["roles_json"]), json.loads(row["scope_json"])
        moved = {a["task_id"]: a["to_slot_id"] for a in reassigns}
        base = [dict(t, slot_id=moved.get(t["id"], t["slot_id"])) for t in body["tasks"]]
        existing = {t["id"] for t in base}
        released = {t["id"] for t in self._coord_tasks(did) if t["status"] == "done" and t["verdict"] in USABLE}
        for i, task in enumerate(new_tasks):
            deps = task.get("depends_on") if isinstance(task, dict) and isinstance(task.get("depends_on"), list) else []
            unreleased = [d for d in deps if isinstance(d, str) and d in existing and d not in released]
            if unreleased and not unreleased_ok:
                raise policy.invalid("an appended task may depend only on released results or on tasks "
                                     "appended with it", field="tasks[%d].depends_on" % (len(base) + i),
                                     tasks=unreleased)
        if len(base) + len(new_tasks) > policy.MAX_TASKS:
            raise policy.invalid("a delegation holds at most %d tasks" % policy.MAX_TASKS, field="tasks")
        allowed, limit = policy.append_allowance(body.get("coordination"))
        if new_tasks and not allowed:       # the rounds' proposals and the user's own additions alike
            raise PolicyError("PLAN_INVALID", "this plan was approved with appending switched off",
                              details={"pattern_rule": "append.off", "field": "tasks"})
        if self._coord_appended(did) + len(new_tasks) > limit:
            raise policy.invalid("at most %d tasks can be appended to one delegation" % limit,
                                 field="tasks")
        params = json.loads(row["pattern_params_json"]) if row["pattern_params_json"] else None
        shape = approved["pattern"]
        if shape == "handoff":              # §3.6: one step at a time, and never back to the slot that handed over
            last = max(self._coord_tasks(did), key=lambda t: t["idx"])
            if len(new_tasks) > 1:
                raise PolicyError("PLAN_INVALID", "a handoff adds exactly one task at a time",
                                  details={"pattern_rule": "handoff.one_at_a_time", "field": "tasks"})
            if new_tasks and isinstance(new_tasks[0], dict) and new_tasks[0].get("slot_id") == last["slot_id"]:
                raise PolicyError("PLAN_INVALID", "a handoff goes to another slot than the task before it",
                                  details={"pattern_rule": "handoff.other_slot", "field": "tasks[%d].slot_id" % len(base)})
            shape = "auto"                  # the single-entry rule holds for the first version only
        plan = policy.validate_plan({"schema_version": 3, "tasks": base + list(new_tasks)}, snapshot,
                                    pattern=shape, pattern_params=params,
                                    review_mode=scope["review_mode"], review=self.review)
        self._check_material_paths(plan, scope)
        return approved, body, plan

    def _coord_settings_after(self, did, approved, old, new_tasks):
        """The coordination settings of the next plan version. They are carried over, except
        under ``handoff``: the task that is handed to becomes the newest checkpoint, as long as
        another hand-over and another round are still possible (§3.6)."""
        settings = old.get("coordination") or policy.coordination_off()
        if approved["pattern"] != "handoff" or not settings["enabled"] or len(new_tasks) != 1:
            return settings
        more = policy.append_allowance(settings)[1] - self._coord_appended(did) - 1 > 0
        if not more or settings["max_rounds"] - self._coord_rounds(did) <= 0:
            return settings
        marks = [m for m in settings["checkpoint_task_ids"] if m != new_tasks[0]["id"]] + [new_tasks[0]["id"]]
        return dict(settings, checkpoint_task_ids=marks)

    def _decision_record(self, did):
        """「主管决策记录」of a supervisor report (§3.6): every approval, verdict, round and what
        was decided about it, taken from the records. Nothing a model says about itself is in it."""
        c = self.conn
        plan = c.execute("SELECT pattern FROM delegate_plans WHERE delegation_id=? AND state='approved'",
                         (did,)).fetchone()
        if not self.coordination or plan is None or plan["pattern"] != "supervisor":
            return []
        lines = ["", "## 主管决策记录", ""]
        for p in c.execute("SELECT version, approved_by FROM delegate_plans WHERE delegation_id=? AND approved_at "
                           "IS NOT NULL ORDER BY version", (did,)).fetchall():
            lines.append("- 计划版本 %d：由用户批准（%s）" % (p["version"], p["approved_by"]))
        for r in c.execute("SELECT task_id, attempt, state, result_json FROM delegate_invocations WHERE "
                           "delegation_id=? AND purpose='review' AND state NOT IN ('reserved','canceled') "
                           "ORDER BY rowid", (did,)).fetchall():
            said = json.loads(r["result_json"])["decision"] if r["result_json"] else None
            verdict = ({"pass": "通过", "redo": "要求返工", "reject": "拒绝"}.get(said, said) if said
                       else "未得出判定（%s）" % r["state"])
            lines.append("- 验收 %s（第 %d 次结果）：%s" % (r["task_id"], r["attempt"], verdict))
        for b in c.execute("SELECT * FROM delegate_coordination WHERE delegation_id=? ORDER BY event_seq",
                           (did,)).fetchall():
            items = ["%s %s" % (p["kind"], p["state"] + ("，生效于版本 %d" % p["applied_version"]
                                                         if p["applied_version"] else ""))
                     for p in self._coord_proposals(did, b["trigger_id"])]
            lines.append("- 协调 %s（%s）：%s，%s%s" % (
                b["trigger_id"], b["trigger_kind"], b["state"], b["reason"] or "—",
                "；建议：" + "、".join(items) if items else "；没有调用" if not b["charged"] else ""))
        for e in c.execute("SELECT payload_json FROM delegate_events WHERE delegation_id=? AND kind='task_status' "
                           "ORDER BY seq", (did,)).fetchall():
            p = json.loads(e["payload_json"])
            if p.get("reason") in ("user_skip", "user_cancel") or p.get("retry"):
                lines.append("- 人工：%s %s" % (p["task_id"], "重试" if p.get("retry") else p["reason"]))
        return lines

    # ------------------------------------------------------------ the user's side
    def _coord_pending(self, did, row, body, acting=True):
        """The suggestion that waits for the user, provided the request names it (§9). To act
        on it, what it was fixed on must still hold; giving it up is always possible."""
        batch = self._coord_open(did)
        if batch is None or batch["state"] != "awaiting_approval":
            raise err(409, "STATE_NOT_ALLOWED", "no coordination suggestion is waiting")
        if body.get("trigger_id") != batch["trigger_id"] or body.get("snapshot_digest") != batch["snapshot_digest"]:
            raise err(409, "REVISION_CONFLICT", "this is not the suggestion on record",
                      trigger_id=batch["trigger_id"])
        if acting and self._coord_digest(did, row, json.loads(batch["cause_entries_json"])) != batch["snapshot_digest"]:
            raise err(409, "PROPOSAL_EXPIRED", "what this suggestion rests on has changed; discard it",
                      trigger_id=batch["trigger_id"])
        return batch

    def _coord_selection(self, did, batch, picked, states):
        props = {p["id"]: p for p in self._coord_proposals(did, batch["trigger_id"], states)
                 if p["kind"] in ("append", "reassign")}
        if (not isinstance(picked, list) or not picked or len(set(picked)) != len(picked)
                or any(not isinstance(p, str) or p not in props for p in picked)):
            raise policy.invalid("proposal_ids must name suggestions of this round that can still be applied",
                                 field="proposal_ids")
        chosen = [p for p in props.values() if p["id"] in picked]       # in the order they were made
        return ([json.loads(p["body_json"])["task"] for p in chosen if p["kind"] == "append"],
                [json.loads(p["body_json"]) for p in chosen if p["kind"] == "reassign"])

    def _coord_cost(self, did, row, draft, plan):
        """Calls the plan with the selected changes still needs, against both limits (§7)."""
        snapshot, tasks = json.loads(row["roles_json"]), self._coord_tasks(did)
        base, scarce_base = self._coord_remaining_base(did, tasks, snapshot)
        slots = {s["slot_id"]: s for s in snapshot["Subagents"]}
        existing = {t["id"] for t in tasks}
        review_scarce = 1 if snapshot["Coordinator"]["cost_class"] == "scarce" else 0
        need = scarce_need = 0
        for task in plan["tasks"]:
            if task["id"] in existing:
                continue
            reviewed = 1 if self._must_review(draft["review_mode"], task) else 0
            need += 1 + reviewed
            scarce_need += (1 if slots[task["slot_id"]]["cost_class"] == "scarce" else 0) + reviewed * review_scarce
        hold = self._synth_hold(row, "coordinate")
        scarce_hold = hold if snapshot["Synthesizer"]["cost_class"] == "scarce" else 0
        return {"need": need, "total": row["used"] + row["reserved"] + base + need + hold,
                "scarce_total": row["scarce_used"] + row["scarce_reserved"] + scarce_base + scarce_need + scarce_hold}

    def _coord_preview(self, did, row, body):
        """``D/plan/preview`` while a suggestion waits: the user's selection becomes a draft
        of the next plan version. Selecting again replaces that draft (§3.5 step 4)."""
        c = self.conn
        batch = self._coord_pending(did, row, body)
        new_tasks, reassigns = self._coord_selection(did, batch, body.get("proposal_ids"), ("queued", "drafting"))
        limits = {}
        for name in ("call_limit", "scarce_limit"):
            value = body.get(name, row[name])
            if isinstance(value, bool) or not isinstance(value, int) or value < row[name]:
                raise policy.invalid("%s cannot be lowered" % name, field=name)
            limits[name] = value
        policy.validate_limits(limits["call_limit"], limits["scarce_limit"], json.loads(row["roles_json"]))
        for action in reassigns:
            why = self._coord_reassign_refusal(did, row, self._coord_tasks(did), action)
            if why:
                raise err(422, "PROPOSAL_NOT_APPLICABLE", "this reassignment no longer applies",
                          task_id=action["task_id"], reason=why)
        approved, old, plan = self._coord_new_plan(did, row, new_tasks, reassigns)
        self._insert_draft(did, plan, approved["pattern"],
                           coordination=self._coord_settings_after(did, approved, old, new_tasks), **limits)
        c.execute("UPDATE delegate_proposals SET state='queued' WHERE delegation_id=? AND trigger_id=? AND "
                  "state='drafting'", (did, batch["trigger_id"]))
        for pid in body["proposal_ids"]:
            c.execute("UPDATE delegate_proposals SET state='drafting' WHERE delegation_id=? AND id=?", (did, pid))
        c.execute("UPDATE delegations SET revision=revision+1 WHERE id=?", (did,))
        self._coord_event(did, batch["trigger_id"], previewed=list(body["proposal_ids"]))
        return 200, self.snapshot(did), did, []

    def _coord_switch(self, did, row, draft, plan, reassigns, limits, actor):
        """The one place a later plan version takes effect: both budgets are checked for what
        the plan still needs, the old version is superseded, the draft approved, new tasks
        inserted and moved slots rewritten. Returns the version, the tasks as they were, the time."""
        c, tasks = self.conn, self._coord_tasks(did)
        cost = self._coord_cost(did, row, draft, plan)
        if cost["total"] > limits["call_limit"]:
            raise err(422, "BUDGET_INSUFFICIENT", "call_limit does not cover the plan with these changes",
                      shortfall=cost["total"] - limits["call_limit"])
        if cost["scarce_total"] > limits["scarce_limit"]:
            raise err(422, "SCARCE_BUDGET_INSUFFICIENT", "scarce_limit does not cover the plan with these changes",
                      shortfall=cost["scarce_total"] - limits["scarce_limit"])
        now, version = self.clock(), draft["version"]
        c.execute("UPDATE delegate_plans SET state='superseded' WHERE delegation_id=? AND state='approved'", (did,))
        c.execute("UPDATE delegate_plans SET state='approved', approved_by=?, approved_at=? WHERE delegation_id=? "
                  "AND version=?", (actor, now, did, version))
        existing = {t["id"]: t for t in tasks}
        idx = max(t["idx"] for t in tasks) + 1
        suggested = {t["id"] for t in plan["tasks"] if t["id"] not in existing and t.get("verify")}
        for task in plan["tasks"]:
            if task["id"] in existing:
                continue
            sources = self._review_sources(draft["review_mode"], task, suggested)
            if sources:
                task = dict(task, review_source=sources)
            c.execute(
                "INSERT INTO delegate_tasks(delegation_id,id,introduced_version,idx,spec_json,slot_id,"
                "spec_version,must_review,status) VALUES(?,?,?,?,?,?,?,?,'pending')",
                (did, task["id"], version, idx, json.dumps(task, ensure_ascii=False), task["slot_id"], version,
                 1 if sources else 0))
            idx += 1
        for action in reassigns:            # never claimed, so nothing that ran refers to the old slot
            spec = dict(json.loads(existing[action["task_id"]]["spec_json"]), slot_id=action["to_slot_id"])
            c.execute("UPDATE delegate_tasks SET slot_id=?, spec_json=?, spec_version=? WHERE delegation_id=? "
                      "AND id=?", (action["to_slot_id"], json.dumps(spec, ensure_ascii=False), version, did,
                                   action["task_id"]))
        c.execute("UPDATE delegations SET call_limit=?, scarce_limit=? WHERE id=?",
                  (limits["call_limit"], limits["scarce_limit"], did))
        return version, existing, now

    def _coord_approve(self, did, row, body, actor):
        """``D/approve`` of a previewed selection: one transaction that checks everything
        again and switches the plan version (§3.5 step 5). Tasks that ran keep their records."""
        c = self.conn
        batch = self._coord_pending(did, row, body)
        draft = self._draft(did)
        if draft is None:
            raise err(409, "STATE_NOT_ALLOWED", "preview the selection before approving it")
        if body.get("plan_version") != draft["version"] or body.get("plan_digest") != draft["digest"]:
            raise err(409, "PLAN_DIGEST_STALE", "preview again before approving", plan_version=draft["version"])
        limits = json.loads(draft["scope_json"])
        if limits["call_limit"] < row["call_limit"] or limits["scarce_limit"] < row["scarce_limit"]:
            raise err(409, "PLAN_DIGEST_STALE", "limits were raised; preview again", plan_version=draft["version"])
        for name in ("call_limit", "scarce_limit"):
            if type(body.get(name)) is not int or body[name] != limits[name]:
                raise policy.invalid("%s must match the approved digest" % name, field=name)
        drafting = self._coord_proposals(did, batch["trigger_id"], ("drafting",))
        picked = body.get("proposal_ids")
        if not isinstance(picked, list) or sorted(map(str, picked)) != sorted(p["id"] for p in drafting):
            raise err(409, "PLAN_DIGEST_STALE", "the selection changed; preview again", plan_version=draft["version"])
        new_tasks, reassigns = self._coord_selection(did, batch, picked, ("drafting",))
        tasks = self._coord_tasks(did)
        for action in reassigns:
            why = self._coord_reassign_refusal(did, row, tasks, action)
            if why:
                raise err(422, "PROPOSAL_NOT_APPLICABLE", "this reassignment no longer applies",
                          task_id=action["task_id"], reason=why)
        approved, old, plan = self._coord_new_plan(did, row, new_tasks, reassigns)
        if policy.canonical_json(plan["tasks"]) != policy.canonical_json(json.loads(draft["body_json"])["tasks"]):
            raise err(409, "PLAN_DIGEST_STALE", "preview again before approving", plan_version=draft["version"])
        version, existing, now = self._coord_switch(did, row, draft, plan, reassigns, limits, actor)
        decision = json.dumps({"by": actor, "at": now}, ensure_ascii=False)
        c.execute("UPDATE delegate_proposals SET state='approved', applied_version=?, decision_json=? WHERE "
                  "delegation_id=? AND trigger_id=? AND state='drafting'", (version, decision, did, batch["trigger_id"]))
        c.execute("UPDATE delegate_proposals SET state='rejected', decision_json=? WHERE delegation_id=? AND "
                  "trigger_id=? AND state='queued'", (decision, did, batch["trigger_id"]))
        self._event(did, "plan", {"version": version, "digest": draft["digest"], "approved": True,
                                  "trigger_id": batch["trigger_id"], "added": sorted(set(
                                      t["id"] for t in plan["tasks"]) - set(existing)),
                                  "reassigned": [a["task_id"] for a in reassigns],
                                  "quota_context": self._quota_context(actor, row, body.get("quota_view"))})
        self._coord_end(did, batch, "resolved", "approved", applied_version=version, decided_by=actor)
        self._set_status(did, "running")
        spawns = self._schedule(did)
        return 200, self.snapshot(did), did, spawns

    def _coord_resume(self, did):
        """Back to the plan as it was (§5.1): what can run runs, a finished plan is reported,
        and anything else is put to the user by the same pass."""
        self._set_status(did, "running", bump=False)
        return self._schedule(did)

    def coordination_discard(self, actor, did, body):
        """``D/coordination/discard``: give up whatever a round suggested, previewed or not.
        The call that was spent stays spent, and its facts are not asked about again."""
        def run():
            row = self._row(did)
            if not self.coordination:
                raise err(404, "NOT_FOUND", "no such resource")
            self._check_revision(row, body)
            batch = self._coord_pending(did, row, body, acting=False)
            reason = body.get("reason", "")
            if not isinstance(reason, str):
                raise policy.invalid("reason must be text", field="reason")
            self._coord_drop_draft(did, "rejected")
            self._coord_end(did, batch, "discarded", "user_discard", decided_by=actor,
                            note=prompts.one_line(reason)[:300])
            spawns = self._coord_resume(did)
            return 200, self.snapshot(did), did, spawns
        return self.command(actor, body.pop("_key", None), "coordination_discard", did, body, run)

    def _coord_adopt(self, did, row, body, actor):
        """``D/synthesize`` while a suggestion waits. Only a ``finalize`` can be taken this
        way, and only by a request that names it; anything else has to be discarded first."""
        batch = self._coord_open(did)
        pending = self._coord_proposals(did, batch["trigger_id"], ("queued", "drafting")) if batch else []
        if batch is None or batch["state"] != "awaiting_approval" or not any(p["kind"] == "finalize" for p in pending):
            raise err(409, "STATE_NOT_ALLOWED", "discard the pending suggestion before an early synthesis")
        batch = self._coord_pending(did, row, body)
        self.conn.execute(
            "UPDATE delegate_proposals SET state='approved', decision_json=? WHERE delegation_id=? AND trigger_id=? "
            "AND kind='finalize' AND state IN ('queued','drafting')",
            (json.dumps({"by": actor, "at": self.clock()}), did, batch["trigger_id"]))
        self._coord_end(did, batch, "resolved", "finalize_adopted", decided_by=actor)

    # ------------------------------------------------------------ manual append and its hold (§9, §5.3)
    def _hold(self, row):
        """The dispatch hold of a manual append that waits for calls in flight, or None."""
        if not self.coordination or not row["dispatch_hold_json"]:
            return None
        return json.loads(row["dispatch_hold_json"])

    def _manual_draft(self, row):
        """Who added what, when the draft that waits for approval came from the user and not from a round."""
        return json.loads(row["scope_json"]).get("manual_draft") if self.coordination else None

    def _hold_clear(self, did, why=None):
        """Drop the hold and the mark of a manual draft. With ``why`` it is told as an event."""
        row = self._row(did)
        scope = json.loads(row["scope_json"])
        if not self.coordination or (not row["dispatch_hold_json"] and "manual_draft" not in scope):
            return
        scope.pop("manual_draft", None)
        self.conn.execute("UPDATE delegations SET dispatch_hold_json=NULL, scope_json=?, revision=revision+1 "
                          "WHERE id=?", (json.dumps(scope, ensure_ascii=False), did))
        if why and row["dispatch_hold_json"]:
            self._event(did, "plan", {"hold": "released", "reason": why})

    def _hold_step(self, did):
        """Scheduler's side: while a hold stands nothing new is claimed, reviews included. An
        exit that cannot be confirmed lifts it, so the other branches go on (§9)."""
        hold = self._hold(self._row(did))
        if hold is None:
            return False
        if self.conn.execute("SELECT COUNT(*) FROM delegate_invocations WHERE delegation_id=? AND state='unknown'",
                             (did,)).fetchone()[0]:
            self._hold_clear(did, "exit_unconfirmed")
            return False
        return True

    def _hold_ready(self, did):
        """Everything in flight is over: say so once. The hold stays until the user previews or withdraws."""
        hold = self._hold(self._row(did))
        if hold and not hold.get("ready"):
            hold["ready"] = True
            self.conn.execute("UPDATE delegations SET dispatch_hold_json=?, revision=revision+1 WHERE id=?",
                              (json.dumps(hold, ensure_ascii=False), did))
            self._event(did, "plan", {"hold": "ready", "plan_version": hold["plan_version"]})

    def _manual_preview(self, did, row, body, actor):
        """``D/plan/preview`` with ``source: manual``: the user adds tasks to a running plan. No
        model is asked and no round is used. With calls in flight the request only sets the
        hold and answers 202; asked again once they are over, it becomes the draft."""
        scope = json.loads(row["scope_json"])
        redo = row["status"] == "awaiting_approval" and self._manual_draft(row) is not None
        if not redo and (row["phase"] != "execution" or row["status"] not in ("running", "needs_attention")
                         or scope.get("view_compromised") or self._coord_open(did) is not None):
            raise err(409, "STATE_NOT_ALLOWED", "tasks cannot be added now")
        tasks = body.get("tasks")
        if not isinstance(tasks, list) or not tasks or any(not isinstance(x, dict) for x in tasks):
            raise policy.invalid("tasks must be a list of the tasks to add", field="tasks")
        limits = {}
        for name in ("call_limit", "scarce_limit"):
            value = body.get(name, row[name])
            if isinstance(value, bool) or not isinstance(value, int) or value < row[name]:
                raise policy.invalid("%s cannot be lowered" % name, field=name)
            limits[name] = value
        policy.validate_limits(limits["call_limit"], limits["scarce_limit"], json.loads(row["roles_json"]))
        # With calls in flight the request only holds, and one rule waits for the draft: a step may
        # come after a task that is not released yet. In a pipeline that is the only place a step
        # fits, and without the hold the report would start the moment that task is released
        # (seen 2026-12-28). Every other rule is checked now, and all of them again for the draft.
        if not redo and self._active_count(did):
            self._coord_new_plan(did, row, tasks, [], unreleased_ok=True)
            if self._hold(row) is None:
                self.conn.execute("UPDATE delegations SET dispatch_hold_json=? WHERE id=?", (json.dumps(
                    {"by": actor, "at": self.clock(), "plan_version": row["plan_version"]}, ensure_ascii=False), did))
                self._event(did, "plan", {"hold": "set", "plan_version": row["plan_version"]})
            self.conn.execute("UPDATE delegations SET revision=revision+1 WHERE id=?", (did,))
            return 202, self.snapshot(did), did, []
        approved, old, plan = self._coord_new_plan(did, row, tasks, [])
        self._insert_draft(did, plan, approved["pattern"],
                           coordination=self._coord_settings_after(did, approved, old, tasks), **limits)
        scope["manual_draft"] = {"by": actor, "at": self.clock(), "added": [x["id"] for x in tasks]}
        self.conn.execute("UPDATE delegations SET dispatch_hold_json=NULL, reason=NULL, scope_json=?, "
                          "revision=revision+1 WHERE id=?", (json.dumps(scope, ensure_ascii=False), did))
        if not redo:
            self._set_status(did, "awaiting_approval", bump=False)
        return 200, self.snapshot(did), did, []

    def _manual_approve(self, did, row, body, actor):
        """``D/approve`` of a manual append: the same checks and the same switch as a round's."""
        manual, draft = self._manual_draft(row), self._draft(did)
        if draft is None:
            raise err(409, "STATE_NOT_ALLOWED", "nothing to approve")
        if body.get("plan_version") != draft["version"] or body.get("plan_digest") != draft["digest"]:
            raise err(409, "PLAN_DIGEST_STALE", "preview again before approving", plan_version=draft["version"])
        limits = json.loads(draft["scope_json"])
        if limits["call_limit"] < row["call_limit"] or limits["scarce_limit"] < row["scarce_limit"]:
            raise err(409, "PLAN_DIGEST_STALE", "limits were raised; preview again", plan_version=draft["version"])
        for name in ("call_limit", "scarce_limit"):
            if type(body.get(name)) is not int or body[name] != limits[name]:
                raise policy.invalid("%s must match the approved digest" % name, field=name)
        drafted = json.loads(draft["body_json"])["tasks"]
        new_tasks = [x for x in drafted if x["id"] in set(manual["added"])]
        approved, old, plan = self._coord_new_plan(did, row, new_tasks, [])
        if policy.canonical_json(plan["tasks"]) != policy.canonical_json(drafted):
            raise err(409, "PLAN_DIGEST_STALE", "preview again before approving", plan_version=draft["version"])
        version, existing, now = self._coord_switch(did, row, draft, plan, [], limits, actor)
        self._event(did, "plan", {"version": version, "digest": draft["digest"], "approved": True, "source": "manual",
                                  "added": manual["added"], "reassigned": [],
                                  "quota_context": self._quota_context(actor, row, body.get("quota_view"))})
        self._hold_clear(did)
        self._set_status(did, "running")
        spawns = self._schedule(did)
        return 200, self.snapshot(did), did, spawns

    def _manual_reject(self, did, row, actor):
        """``D/reject`` of a manual append: its draft, or the hold that has no draft yet."""
        if row["status"] == "awaiting_approval" and self._manual_draft(row) is not None:
            self._coord_drop_draft(did, "rejected")
            self._hold_clear(did)
            return 200, None, did, self._coord_resume(did)
        if self._hold(row) is not None and row["status"] in ("running", "interrupted"):
            self._hold_clear(did, "withdrawn")
            spawns = self._schedule(did) if row["status"] == "running" else []
            return 200, None, did, spawns
        raise err(409, "STATE_NOT_ALLOWED", "nothing to reject")

    # ------------------------------------------------------------ views
    def _coord_batch_view(self, did, b):
        snap = json.loads(b["snapshot_json"] or "{}")
        reply = None
        if b["invocation_id"]:
            r = self.conn.execute("SELECT result_json FROM delegate_invocations WHERE id=?",
                                  (b["invocation_id"],)).fetchone()
            reply = json.loads(r["result_json"]) if r and r["result_json"] else None
        return {"trigger_id": b["trigger_id"], "kind": b["trigger_kind"], "kinds": snap.get("kinds", []),
                "state": b["state"], "reason": b["reason"], "charged": bool(b["charged"]),
                "plan_version": b["plan_version"], "snapshot_digest": b["snapshot_digest"],
                "invocation_id": b["invocation_id"], "created_at": b["created_at"], "updated_at": b["updated_at"],
                "entries": json.loads(b["cause_entries_json"]),
                "facts": [snap["facts"][e] for e in sorted(snap.get("facts", {}))],
                "advice": reply["reason"] if reply else None, "refused": reply["refused"] if reply else [],
                "proposals": [{"id": p["id"], "kind": p["kind"], "state": p["state"],
                               "applied_version": p["applied_version"], "body": json.loads(p["body_json"])}
                              for p in self._coord_proposals(did, b["trigger_id"])]}

    def _coord_view(self, did, row):
        """The ``coordination`` part of a snapshot: the settings in force, the rounds used,
        the batch that is open and how the last one ended."""
        settings = self._coord_settings(did)
        out = {"settings": settings, "rounds": {"used": self._coord_rounds(did), "max": settings["max_rounds"]},
               "open": None, "last": None}
        batch = self._coord_open(did)
        if batch is not None:
            out["open"] = self._coord_batch_view(did, batch)
        last = self.conn.execute(
            "SELECT * FROM delegate_coordination WHERE delegation_id=? AND state NOT IN ('queued','consulting',"
            "'awaiting_approval') ORDER BY event_seq DESC LIMIT 1", (did,)).fetchone()
        if last is not None:
            out["last"] = {k: last[k] for k in ("trigger_id", "trigger_kind", "state", "reason", "charged")}
        return out

    def _coord_adjustment(self, did, row, plan_row):
        """What a draft made from a suggestion changes, for the approval card."""
        batch = self._coord_open(did)
        manual = self._manual_draft(row)
        if batch is None and manual and plan_row["state"] == "draft" and row["plan_version"]:
            cost = self._coord_cost(did, row, plan_row, {"tasks": json.loads(plan_row["body_json"])["tasks"]})
            limits = json.loads(plan_row["scope_json"])
            return {"source": "manual", "trigger_id": None, "base_version": row["plan_version"], "proposal_ids": [],
                    "added": manual["added"], "reassigned": [], "calls_needed": cost["need"],
                    "shortfall": max(0, cost["total"] - limits["call_limit"]),
                    "scarce_shortfall": max(0, cost["scarce_total"] - limits["scarce_limit"])}
        if batch is None or plan_row["state"] != "draft" or not row["plan_version"]:
            return None
        chosen = self._coord_proposals(did, batch["trigger_id"], ("drafting",))
        plan = {"tasks": json.loads(plan_row["body_json"])["tasks"]}
        cost = self._coord_cost(did, row, plan_row, plan)
        limits = json.loads(plan_row["scope_json"])
        return {"trigger_id": batch["trigger_id"], "base_version": row["plan_version"],
                "proposal_ids": [p["id"] for p in chosen],
                "added": [json.loads(p["body_json"])["task"]["id"] for p in chosen if p["kind"] == "append"],
                "reassigned": [{k: json.loads(p["body_json"])[k] for k in ("task_id", "from_slot_id", "to_slot_id")}
                               for p in chosen if p["kind"] == "reassign"],
                "calls_needed": cost["need"],
                "shortfall": max(0, cost["total"] - limits["call_limit"]),
                "scarce_shortfall": max(0, cost["scarce_total"] - limits["scarce_limit"])}

    def coordination_log(self, did, after=None, limit=20):
        """``GET D/coordination``: every round with what set it off, what was suggested, what
        Arena refused, what the user decided and the version that took effect. Reads only."""
        with self.lock:
            self._row(did)
            if not self.coordination:
                raise err(404, "NOT_FOUND", "no such resource")
            try:
                limit = max(1, min(int(limit), 100))
                start = int(after) if after not in (None, "") else 0
            except (TypeError, ValueError):
                raise err(400, "BAD_REQUEST", "after and limit must be integers")
            rows = self.conn.execute(
                "SELECT * FROM delegate_coordination WHERE delegation_id=? AND event_seq>? ORDER BY event_seq "
                "LIMIT ?", (did, start, limit + 1)).fetchall()
            return {"batches": [self._coord_batch_view(did, b) for b in rows[:limit]],
                    "next": rows[limit - 1]["event_seq"] if len(rows) > limit else None}
