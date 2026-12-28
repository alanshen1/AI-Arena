"""Work that belongs to no delegation: capability probes and quota reads
(spec §6.2, §6.6, §9). Neither touches a delegation's ledger or event stream.
"""
import base64
import hashlib
import hmac
import json
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path

from . import delegate_policy as policy
from .arena_delegate import MAX_ACTIVE, err
from .delegate_runner import Launch, QuotaError, exit_evidence, host_boot_id, make_call_dir, prepare_call_dir

PROBE_ACTIVE = ("starting", "running", "collecting", "unknown")
QUOTA_TIMEOUT = 20
QUOTA_STALE = 10 * 60
QUOTA_MIN_IDLE, QUOTA_MIN_BUSY = 60, 300
QUOTA_CREDENTIALS_MAX, QUOTA_CREDENTIAL_CHARS = 16, 2048


def reset_passed(reset_time, now):
    """True when a window's reset moment is known and behind us. The number read before it
    says nothing about the window that began after it (§6.6, M51512-001)."""
    if not isinstance(reset_time, str) or not reset_time:
        return False
    try:
        at = datetime.fromisoformat(reset_time.replace("Z", "+00:00"))
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.timestamp() <= now


class Sidecar:
    def __init__(self, engine, root, config):
        self.engine, self.conn = engine, engine.conn
        self.root = Path(root)
        self.config = config
        self.launches = {}
        # Signs what an approval page was shown (M51512-002). Kept in memory: after a restart
        # an older credential cannot be checked and counts as unknown.
        self._quota_key = secrets.token_bytes(32)

    # ---------------------------------------------------------------- probes
    def start_probe(self, actor, key, body):
        e = self.engine
        tool, access = body.get("tool"), body.get("access")
        model = body.get("model", policy.DEFAULT_MODEL)
        if not isinstance(tool, str) or not isinstance(access, str) or not isinstance(model, str):
            raise policy.invalid("tool, access and model must be strings", field="tool")
        adapter = e.adapters.get(tool)
        if adapter is None or access not in adapter.probe_access:
            raise err(422, "CAPABILITY_UNVERIFIED", "this tool has no probe for that capability")
        if getattr(adapter, "admission_only", False):
            raise err(422, "CAPABILITY_UNVERIFIED",
                      "this tool is admitted with delegate_admission while the service is stopped")
        if body.get("confirm") is not True or not isinstance(body.get("purpose"), str):
            raise policy.invalid("a probe needs a stated purpose and explicit confirmation", field="confirm")

        def run():
            c = e.conn
            active = c.execute(
                "SELECT id FROM delegate_probes WHERE tool=? AND access=? AND state IN (?,?,?,?)",
                (tool, access, *PROBE_ACTIVE)).fetchone()
            if active:
                raise err(409, "PROBE_ACTIVE", "a probe for this capability is in flight",
                          probe_id=active["id"])
            if e._active_count() >= MAX_ACTIVE:
                raise err(429, "CONCURRENCY_FULL", "all call slots are busy")
            pid = "B" + secrets.token_hex(6)
            c.execute(
                "INSERT INTO delegate_probes(id,actor,access,grant_json,model_scope_hash,tool,requested_model,"
                "state,created_at) VALUES(?,?,?,?,?,?,?,'starting',?)",
                (pid, actor, access, json.dumps({"purpose": body["purpose"], "confirmed": True}),
                 policy.digest({"model": model}), tool, model, e.clock()))
            return 202, {"probe_id": pid, "state": "starting"}, None, [lambda: self._run_probe(pid)]
        return e.command(actor, key, "probe", None, body, run)

    def _run_probe(self, pid):
        e = self.engine
        with e.tx() as c:
            row = c.execute("SELECT * FROM delegate_probes WHERE id=?", (pid,)).fetchone()
            if row is None or row["state"] != "starting":
                return
            if row["cancel_requested_at"] or e.closed:
                c.execute("UPDATE delegate_probes SET state=?, launch_state='not_started', ended_at=? WHERE id=?",
                          ("canceled" if row["cancel_requested_at"] else "failed", e.clock(), pid))
                return
            tool, access, model = row["tool"], row["access"], row["requested_model"]
        adapter = e.adapters[tool]
        call_dir = make_call_dir(self.root / "probes" / pid)
        try:
            env = adapter.prepare(call_dir)
            prepare_call_dir(call_dir, adapter.probe_argv(access, model), "")
        except Exception:
            adapter.cleanup(call_dir)
            if not e.closed:
                with e.tx() as c:
                    c.execute("UPDATE delegate_probes SET state='failed', launch_state='not_started', "
                              "ended_at=? WHERE id=?", (e.clock(), pid))
                e.tick_all()
            return
        with e.tx() as c:
            row = c.execute("SELECT * FROM delegate_probes WHERE id=?", (pid,)).fetchone()
            if row is None or row["cancel_requested_at"] or e.closed:
                c.execute("UPDATE delegate_probes SET state=?, launch_state='not_started', ended_at=? WHERE id=?",
                          ("canceled" if row and row["cancel_requested_at"] else "failed", e.clock(), pid))
                stop_early = True
            else:
                c.execute("UPDATE delegate_probes SET launch_state='permitted', log_path=?, "
                          "process_identity_json=? WHERE id=?",
                          (str(call_dir), json.dumps({"host_boot_id": host_boot_id()}), pid))
                stop_early = False
        if stop_early:
            adapter.cleanup(call_dir)
            if not e.closed:
                e.tick_all()
            return
        launch = Launch(call_dir, env=env)
        identity = launch.start()
        abort_launch = False
        with e.tx() as c:
            row = c.execute("SELECT * FROM delegate_probes WHERE id=?", (pid,)).fetchone()
            if identity is None or row["cancel_requested_at"] or e.closed:
                abort_launch = identity is not None
                c.execute("UPDATE delegate_probes SET state=?, launch_state='not_started', ended_at=? WHERE id=?",
                          ("canceled" if row["cancel_requested_at"] else "failed", e.clock(), pid))
                stop_early = True
            else:
                c.execute("UPDATE delegate_probes SET state='running', launch_state='started', started_at=?, "
                          "process_identity_json=? WHERE id=?", (e.clock(), json.dumps(identity), pid))
                self.launches[pid] = launch
                stop_early = False
        if stop_early:
            if abort_launch:
                launch.abort()
            adapter.cleanup(call_dir)
            if not e.closed:
                e.tick_all()
            return
        launch.go()
        code = launch.wait(e.call_timeout)
        gone = launch.end(code)
        probe_passed = False
        fp = None
        if gone:
            if code is not None:
                probe_passed = bool(adapter.probe_ok(launch.stdout(), code, access))
                if probe_passed:
                    fp = adapter.fingerprint()
            adapter.cleanup(call_dir)
        if e.closed:
            return
        with e.tx() as c:
            row = c.execute("SELECT * FROM delegate_probes WHERE id=?", (pid,)).fetchone()
            if gone:
                self.launches.pop(pid, None)
            if not gone:
                c.execute("UPDATE delegate_probes SET state='unknown' WHERE id=?", (pid,))
                return
            if row["cancel_requested_at"]:
                state = "canceled"
            elif probe_passed:
                state = "succeeded"
                self._grant(adapter, row, fp=fp)
            else:
                state = "failed"                                 # no ``verified`` from a failed probe
            c.execute("UPDATE delegate_probes SET state=?, ended_at=?, exit_code=? WHERE id=?",
                      (state, e.clock(), code, pid))
        e.tick_all()

    def _grant(self, adapter, row, fp=None):
        """A successful probe covers exactly the tested tool, access and model scope."""
        fp = fp or adapter.fingerprint()
        self.conn.execute(
            "INSERT OR REPLACE INTO delegate_capabilities(tool,version,exe_fingerprint,flags_hash,"
            "config_fingerprint,access,model_scope_hash,method,state,verified_at,evidence_ref) "
            "VALUES(?,?,?,?,?,?,?,'model_probe','verified',?,?)",
            (row["tool"], fp["version"], fp["exe_fingerprint"], fp["flags_hash"], fp["config_fingerprint"],
             row["access"], row["model_scope_hash"], self.engine.clock(), row["id"]))
        self.engine.clear_stale_capability(row["tool"], row["access"], row["requested_model"])

    def probes(self, pid=None):
        cols = ("id", "tool", "access", "requested_model", "state", "launch_state", "created_at",
                "started_at", "ended_at", "exit_code", "grant_json")
        with self.engine.lock:
            sql = "SELECT %s FROM delegate_probes" % ",".join(cols)
            rows = self.conn.execute(sql + (" WHERE id=?" if pid else " ORDER BY created_at DESC LIMIT 100"),
                                     (pid,) if pid else ()).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["grant"] = json.loads(item.pop("grant_json"))
            item["occupies_slot"] = r["state"] in PROBE_ACTIVE
            item["allowed_actions"] = (["cancel"] if r["state"] in ("starting", "running") else
                                       ["recheck"] if r["state"] == "unknown" else [])
            out.append(item)
        if pid:
            if not out:
                raise err(404, "NOT_FOUND", "no such probe")
            return out[0]
        return {"items": out}

    def cancel_probe(self, pid):
        e = self.engine
        with e.tx() as c:
            row = c.execute("SELECT state FROM delegate_probes WHERE id=?", (pid,)).fetchone()
            if row is None:
                raise err(404, "NOT_FOUND", "no such probe")
            if row["state"] in ("starting", "running"):
                c.execute("UPDATE delegate_probes SET cancel_requested_at=? WHERE id=?", (e.clock(), pid))
                launch = self.launches.get(pid)
                if launch:
                    threading.Thread(target=launch.terminate, daemon=True).start()
        return self.probes(pid)

    def recheck_probe(self, pid):
        e = self.engine
        with e.tx() as c:
            row = c.execute("SELECT * FROM delegate_probes WHERE id=?", (pid,)).fetchone()
            if row is None:
                raise err(404, "NOT_FOUND", "no such probe")
            if row["state"] != "unknown":
                raise err(409, "STATE_NOT_ALLOWED", "this probe is not waiting for a recheck")
            if pid in self.launches:
                self.launches[pid].proc.poll()
            evidence = exit_evidence(row["log_path"], json.loads(row["process_identity_json"] or "{}"),
                                     allow_missing_lock=(row["launch_state"] == "uncertain"))
            if evidence["ok"]:                                   # released, but never ``verified``
                self.launches.pop(pid, None)
                c.execute("UPDATE delegate_probes SET state=?, clearance_json=?, ended_at=? WHERE id=?",
                          ("canceled" if row["cancel_requested_at"] else "failed", json.dumps(evidence),
                           e.clock(), pid))
        if evidence["ok"]:
            adapter = e.adapters.get(row["tool"])
            if adapter and row["log_path"]:
                adapter.cleanup(Path(row["log_path"]))
            e.tick_all()
        return dict(self.probes(pid), cleared=evidence["ok"], evidence=evidence)

    # ---------------------------------------------------------------- quota
    def _fingerprint(self, tool):
        adapter = self.engine.adapters.get(tool)
        return adapter.quota_account() if adapter else None

    def quota_view(self, tool):
        """What the console shows. Unknown stays unknown: never 0% or 100% by default."""
        e = self.engine
        adapter = e.adapters.get(tool)
        if adapter is None or not adapter.quota_source or not getattr(adapter, "has_stable_account_id", False):
            return {"tool": tool, "supported": False, "enabled": False, "state": "unknown"}
        fp = self._fingerprint(tool)
        enabled = self.config.quota_enabled(tool, fp)
        view = {"tool": tool, "supported": True, "enabled": enabled, "state": "unknown", "pools": []}
        if not enabled:                                          # another account's numbers are never shown
            return view
        with e.lock:
            snap = self.conn.execute("SELECT * FROM delegate_quota_snapshots WHERE tool=? AND config_fingerprint=?",
                                     (tool, fp)).fetchone()
            busy = self.conn.execute("SELECT id, state FROM delegate_quota_reads WHERE tool=? AND state IN "
                                     "('starting','running','unknown')", (tool,)).fetchone()
        if busy:
            view["read"] = {"id": busy["id"], "state": busy["state"]}
        if snap is None or snap["state"] == "never":
            return view
        view.update(state=snap["state"], error=snap["error_code"], observed_at=snap["observed_at"],
                    read_id=snap["last_read_id"])
        if snap["windows_json"]:
            pools, now = json.loads(snap["windows_json"]), e.clock()
            for p in pools:                                  # past its reset and not read again: unknown
                for w in p["windows"]:
                    if reset_passed(w.get("reset_time"), now):
                        w["expired"] = True
            view["pools"] = pools
            view["stale"] = now - snap["observed_at"] > QUOTA_STALE
            known = [(w["remaining_fraction"], p["pool"], w["id"]) for p in pools if p["valid"]
                     for w in p["windows"] if not w.get("expired")]
            if not known and any(w.get("expired") for p in pools if p["valid"] for w in p["windows"]):
                view["expired"] = True
            if known:
                frac, pool, window = min(known)
                view["tightest"] = {"pool": pool, "window": window, "remaining_fraction": frac,
                                    "level": "warning" if frac < 0.1 else "notice" if frac < 0.3 else "ok"}
        return view

    # ---------------------------------------------------------------- what an approver was shown
    def _account_tag(self, tool, cached=False):
        """The tool's current account, as an opaque tag. ``cached`` uses the fingerprint the
        engine refreshed before the command began: inside its transaction nothing may compute one."""
        adapter = self.engine.adapters.get(tool)
        if cached and adapter is not None:
            account = adapter.quota_account(self.engine._fingerprint(adapter))
        else:
            account = self._fingerprint(tool)
        return hmac.new(self._quota_key, ("%s|%s" % (tool, account)).encode(), hashlib.sha256).hexdigest()[:24]

    def _sign(self, claim):
        body = base64.urlsafe_b64encode(json.dumps(claim, sort_keys=True, separators=(",", ":")).encode())
        return body.decode() + "." + hmac.new(self._quota_key, body, hashlib.sha256).hexdigest()

    def _verified(self, credential):
        if not isinstance(credential, str) or len(credential) > QUOTA_CREDENTIAL_CHARS:
            return None
        body, _, mac = credential.partition(".")
        if not hmac.compare_digest(mac, hmac.new(self._quota_key, body.encode(), hashlib.sha256).hexdigest()):
            return None
        try:
            return json.loads(base64.urlsafe_b64decode(body.encode()))
        except ValueError:
            return None

    def approval_quota(self, actor, tools):
        """What the approval page shows for each tool the delegation calls. A reading with a
        number carries a credential: this operator, this tool, this account, and exactly the
        number, level, time and failure that were shown. The same reading gives the same
        credential, so a page that polls is not told that something changed."""
        out = []
        for tool in tools:
            view = self.quota_view(tool)
            item = {k: view[k] for k in ("tool", "supported", "enabled", "state", "error", "observed_at",
                                         "stale", "expired", "tightest", "read") if k in view}
            if view.get("tightest"):
                seen = dict(view["tightest"], state=view["state"], stale=bool(view.get("stale")),
                            observed_at=view["observed_at"])
                if view.get("error"):
                    seen["error"] = view["error"]
                item["credential"] = self._sign({"actor": actor, "tool": tool, "account": self._account_tag(tool),
                                                 "seen": seen})
            out.append(item)
        return out

    def witness_quota(self, actor, credentials, tools):
        """The ``quota_context`` of an approval: per tool, the reading its approver was shown, or
        unknown. Only a credential this service signed for this operator and the tool's current
        account counts. Nothing here reads the latest snapshot (§6.6), and nothing here raises."""
        claims, refused = {}, {}
        given = credentials if isinstance(credentials, list) else []
        for claim in map(self._verified, given[:QUOTA_CREDENTIALS_MAX]):
            try:
                tool = claim["tool"]
                if tool not in tools or tool in claims:
                    continue
                if claim["actor"] != actor:
                    refused.setdefault(tool, "other_operator")
                elif claim["account"] != self._account_tag(tool, cached=True):
                    refused.setdefault(tool, "account_changed")
                else:
                    claims[tool] = dict(claim["seen"])
            except (TypeError, KeyError):
                continue
        return [dict(claims[t], tool=t, seen="shown") if t in claims
                else {"tool": t, "seen": "unknown", "why": refused.get(t, "missing")} for t in tools]

    @staticmethod
    def _normalize_pools(pools):
        """Validate each pool. A full window may omit reset_time; anything else
        missing or out of range makes that pool unknown, not zero."""
        out, bad = [], 0
        for p in pools:
            windows, valid = [], isinstance(p.get("pool"), str) and bool(p.get("windows"))
            for w in p.get("windows") or []:
                frac = w.get("remaining_fraction")
                ok = (isinstance(w.get("id"), str) and isinstance(frac, (int, float))
                      and not isinstance(frac, bool) and 0 <= frac <= 1
                      and (w.get("reset_time") or frac == 1))
                valid = valid and ok
                if ok:
                    windows.append({"id": w["id"], "remaining_fraction": frac,
                                    "reset_time": w.get("reset_time")})
            bad += 0 if valid else 1
            out.append({"pool": str(p.get("pool", "?")), "valid": bool(valid),
                        "windows": windows if valid else []})
        good = len(out) - bad
        return out, ("ok" if good and not bad else "partial" if good else "failed")

    def refresh_quota(self, actor, key, body):
        e = self.engine
        tool = body.get("tool")
        if not isinstance(tool, str) or tool not in policy.KNOWN_TOOLS:
            raise policy.invalid("unknown tool", field="tool")
        adapter = e.adapters.get(tool)
        if adapter is None or not adapter.quota_source or not getattr(adapter, "has_stable_account_id", False):
            raise err(422, "QUOTA_UNSUPPORTED", "this tool has no structured quota source")
        fp = self._fingerprint(tool)
        if not self.config.quota_enabled(tool, fp):
            raise err(409, "QUOTA_DISABLED", "quota reading is off for the current account")

        def run():
            c = e.conn
            busy = c.execute("SELECT id, config_fingerprint, state FROM delegate_quota_reads WHERE tool=? "
                             "AND state IN ('starting','running','unknown')", (tool,)).fetchone()
            if busy:                                         # merge into the read in flight
                return 200, {"read_id": busy["id"] if busy["config_fingerprint"] == fp else None,
                             "state": busy["state"], "merged": True}, None, []
            snap = c.execute("SELECT attempted_at FROM delegate_quota_snapshots WHERE tool=? AND "
                             "config_fingerprint=?", (tool, fp)).fetchone()
            running = c.execute("SELECT COUNT(*) FROM delegations WHERE status IN ('planning','running',"
                                "'synthesizing')").fetchone()[0]
            gap = QUOTA_MIN_BUSY if running else QUOTA_MIN_IDLE
            if snap and snap["attempted_at"] and e.clock() - snap["attempted_at"] < gap:
                return 200, {"read_id": None, "state": "throttled",
                             "next_at": snap["attempted_at"] + gap}, None, []
            rid = "Q" + secrets.token_hex(6)
            c.execute("INSERT INTO delegate_quota_reads(id,tool,config_fingerprint,state,created_at) "
                      "VALUES(?,?,?,'starting',?)", (rid, tool, fp, e.clock()))
            c.execute("INSERT INTO delegate_quota_snapshots(tool,config_fingerprint,state,attempted_at) "
                      "VALUES(?,?,'never',?) ON CONFLICT(tool,config_fingerprint) DO UPDATE SET attempted_at=?",
                      (tool, fp, e.clock(), e.clock()))
            return 202, {"read_id": rid, "state": "starting"}, None, [lambda: self._run_read(rid)]
        return e.command(actor, key, "quota_refresh", None, body, run)

    def _run_read(self, rid):
        e = self.engine
        with e.tx() as c:
            row = c.execute("SELECT * FROM delegate_quota_reads WHERE id=?", (rid,)).fetchone()
            if row is None or row["state"] != "starting":
                return
            tool, fp = row["tool"], row["config_fingerprint"]
            if not self.config.quota_enabled(tool, fp) or self._fingerprint(tool) != fp or e.closed:
                c.execute("UPDATE delegate_quota_reads SET state='interrupted', launch_state='not_started', "
                          "ended_at=?, error_code='revoked' WHERE id=?", (e.clock(), rid))
                return
        adapter = e.adapters[tool]
        call_dir = make_call_dir(self.root / "quota" / rid)
        try:
            env = adapter.prepare(call_dir)
            prepare_call_dir(call_dir, adapter.quota_argv(call_dir), "")
        except Exception:
            adapter.cleanup(call_dir)
            if not e.closed:
                with e.tx() as c:
                    c.execute("UPDATE delegate_quota_reads SET state='failed', launch_state='not_started', "
                              "ended_at=?, error_code='prepare_failed' WHERE id=?", (e.clock(), rid))
            return
        with e.tx() as c:
            if not self.config.quota_enabled(tool, fp) or self._fingerprint(tool) != fp or e.closed:
                c.execute("UPDATE delegate_quota_reads SET state='interrupted', launch_state='not_started', "
                          "ended_at=?, error_code='revoked' WHERE id=?", (e.clock(), rid))
                stop_early = True
            else:
                c.execute("UPDATE delegate_quota_reads SET launch_state='permitted', "
                          "process_identity_json=? WHERE id=?",
                          (json.dumps({"host_boot_id": host_boot_id()}), rid))
                stop_early = False
        if stop_early:
            adapter.cleanup(call_dir)
            return
        launch = Launch(call_dir, env=env)
        identity = launch.start()
        abort_launch = False
        with e.tx() as c:
            revoked = not self.config.quota_enabled(tool, fp) or self._fingerprint(tool) != fp
            if identity is None or revoked or e.closed:
                abort_launch = identity is not None
                c.execute("UPDATE delegate_quota_reads SET state=?, launch_state='not_started', ended_at=?, "
                          "error_code=? WHERE id=?",
                          ("interrupted" if revoked else "failed", e.clock(),
                           "revoked" if revoked else "launch_failed", rid))
                stop_early = True
            else:
                c.execute("UPDATE delegate_quota_reads SET state='running', launch_state='started', "
                          "process_identity_json=? WHERE id=?", (json.dumps(identity), rid))
                self.launches[rid] = launch
                stop_early = False
        if stop_early:
            if abort_launch:
                launch.abort()
            adapter.cleanup(call_dir)
            return
        launch.go()
        code = launch.wait(QUOTA_TIMEOUT)
        gone = launch.end(code)
        pools, state, error = None, "failed", "timeout" if code is None else None
        if gone:
            if code == 0:
                try:
                    pools, state = self._normalize_pools(adapter.parse_quota(launch.stdout()))
                    error = None if state == "ok" else "partial" if state == "partial" else "no_valid_pool"
                except QuotaError as refused:                 # the tool answered: keep its reason
                    error = refused.code
                except (ValueError, KeyError, TypeError, AttributeError):
                    error = "unparseable"
            elif code is not None:
                error = "tool_error"
            adapter.cleanup(call_dir)
        if e.closed:
            return
        with e.tx() as c:
            if gone:
                self.launches.pop(rid, None)
            if not gone:                                         # stops further reads for this tool only
                self.launches[rid] = launch
                c.execute("UPDATE delegate_quota_reads SET state='unknown' WHERE id=?", (rid,))
                return
            c.execute("UPDATE delegate_quota_reads SET state=?, ended_at=?, error_code=? WHERE id=?",
                      ("succeeded" if state in ("ok", "partial") else "failed", e.clock(), error, rid))
            # only a still-authorized result for the same account may update the display
            if self.config.quota_enabled(tool, fp) and self._fingerprint(tool) == fp:
                if state in ("ok", "partial"):
                    c.execute("UPDATE delegate_quota_snapshots SET state=?, windows_json=?, observed_at=?, "
                              "error_code=?, last_read_id=? WHERE tool=? AND config_fingerprint=?",
                              (state, json.dumps(pools), e.clock(), error, rid, tool, fp))
                else:                                            # keep the last good value, show the failure
                    c.execute("UPDATE delegate_quota_snapshots SET state='failed', error_code=?, last_read_id=? "
                              "WHERE tool=? AND config_fingerprint=?", (error, rid, tool, fp))

    def cancel_quota_read(self, tool):
        """D6: when quota reading is turned off, terminate any in-flight read immediately."""
        with self.engine.lock:
            rows = self.conn.execute("SELECT id FROM delegate_quota_reads WHERE tool=? AND state IN "
                                     "('starting','running')", (tool,)).fetchall()
        for r in rows:
            launch = self.launches.get(r["id"])
            if launch:
                threading.Thread(target=launch.terminate, daemon=True).start()

    def shutdown(self):
        with self.engine.lock:              # a launch is registered under this lock, after it checked ``closed``
            self.engine.closed = True
            launches = list(self.launches.values())
            self.launches.clear()
        for launch in launches:
            launch.terminate()

    def recheck_read(self, rid):
        e = self.engine
        with e.tx() as c:
            row = c.execute("SELECT * FROM delegate_quota_reads WHERE id=?", (rid,)).fetchone()
            if row is None:
                raise err(404, "NOT_FOUND", "no such read")
            if row["state"] != "unknown":
                raise err(409, "STATE_NOT_ALLOWED", "this read is not waiting for a recheck")
            if rid in self.launches:
                self.launches[rid].proc.poll()
            evidence = exit_evidence(self.root / "quota" / rid, json.loads(row["process_identity_json"] or "{}"),
                                     allow_missing_lock=(row["launch_state"] == "uncertain"))
            if evidence["ok"]:
                self.launches.pop(rid, None)
                c.execute("UPDATE delegate_quota_reads SET state='interrupted', clearance_json=?, ended_at=? "
                          "WHERE id=?", (json.dumps(evidence), e.clock(), rid))
        if evidence["ok"]:
            adapter = e.adapters.get(row["tool"])
            if adapter:
                adapter.cleanup(self.root / "quota" / rid)
        return {"read_id": rid, "cleared": evidence["ok"], "evidence": evidence}

    def recover(self):
        """After a restart nothing is replayed. Pending entries end as interrupted;
        permitted/running entries are checked against launcher.lock & host_boot_id."""
        e = self.engine
        cleanup_dirs = []
        with e.tx() as c:
            for table, subdir in (("delegate_probes", "probes"), ("delegate_quota_reads", "quota")):
                rows = c.execute("SELECT * FROM %s WHERE state IN ('starting','running','collecting')"
                                 % table).fetchall()
                for row in rows:
                    call_dir = Path(row["log_path"]) if "log_path" in row.keys() and row["log_path"] else (
                        self.root / subdir / row["id"])
                    ident = json.loads(row["process_identity_json"] or "{}")
                    if row["state"] == "starting" and row["launch_state"] == "pending":
                        c.execute("UPDATE %s SET state='interrupted', launch_state='not_started', ended_at=? "
                                  "WHERE id=?" % table, (e.clock(), row["id"]))
                    elif row["state"] == "starting" and row["launch_state"] == "permitted":
                        ev = exit_evidence(call_dir, ident, allow_missing_lock=True)
                        if ev["ok"] and ev.get("same_boot"):
                            c.execute("UPDATE %s SET state='interrupted', launch_state='not_started', "
                                      "clearance_json=?, ended_at=? WHERE id=?" % table,
                                      (json.dumps(ev), e.clock(), row["id"]))
                            cleanup_dirs.append((row["tool"], call_dir))
                        else:
                            c.execute("UPDATE %s SET state='unknown', launch_state='uncertain' WHERE id=?"
                                      % table, (row["id"],))
                    else:
                        ev = exit_evidence(call_dir, ident)
                        if ev["ok"]:
                            c.execute("UPDATE %s SET state='interrupted', clearance_json=?, ended_at=? WHERE id=?"
                                      % table, (json.dumps(ev), e.clock(), row["id"]))
                            cleanup_dirs.append((row["tool"], call_dir))
                        else:
                            c.execute("UPDATE %s SET state='unknown' WHERE id=?" % table, (row["id"],))
        for tool, call_dir in cleanup_dirs:
            adapter = e.adapters.get(tool)
            if adapter and call_dir.exists():
                adapter.cleanup(call_dir)
