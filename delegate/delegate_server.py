"""Delegate's own loopback HTTP service (spec §9, §9.0, §11.1).

Startup order: data root -> instance lock -> listen port -> owner binding
-> storage check and migration -> ready. Business requests get 503 until
ready. Sessions travel only in ``Authorization: Bearer``; this service never
sends ``Set-Cookie`` and never reads ``Cookie``.
"""
import argparse
import hmac
import json
import os
import secrets
import shlex
import shutil
import signal
import socket
import socketserver
import sqlite3
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from . import PHASE, SPEC_VERSION
from . import delegate_policy as policy
from .delegate_instance import DataRoot, InstanceError, new_boot_id
from .delegate_store import Store, StoreError
from .arena_delegate import Engine, display_title
from .delegate_runner import FakeAdapter
from .delegate_sidecar import Sidecar
from .delegate_usage import HeaderUsage
from . import delegate_admin as admin
from . import delegate_admission as admission
from . import delegate_trace as trace
from . import delegate_docs as docs

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_FILES = {
    "composer.css": "text/css; charset=utf-8",
    "composer.js": "text/javascript; charset=utf-8",
    "composer.svg": "image/svg+xml",
    "delegate.css": "text/css; charset=utf-8",
    "history.js": "text/javascript; charset=utf-8",
    "delegate.js": "text/javascript; charset=utf-8",
}
DEFAULT_PORT = 8766
# AI Arena keeps the model lists it last read from each CLI here; the team drawer offers the same ones
ARENA_MODELS_FILE = Path(os.environ.get("ARENA_MODELS", Path(__file__).resolve().parent.parent / "models_cache.json"))


def arena_models():
    try:
        return json.loads(ARENA_MODELS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
LOGIN_TTL = 60            # seconds a login request stays claimable
SESSION_TTL = 30 * 60
MAX_PENDING_LOGINS = 5
MAX_BODY = 256 * 1024


class ApiError(Exception):
    def __init__(self, status, code, message, **details):
        super().__init__(message)
        self.status, self.code, self.details = status, code, details


# ---------------------------------------------------------------- sessions
class SessionManager:
    """One-time login requests and short-lived in-memory sessions (§9.0).

    A page asks for a request number and a random challenge. A person
    confirms the number through the protected local channel. Only the page
    holding the challenge can then claim the session, exactly once.
    """

    def __init__(self, boot_id, actor="local", clock=time.time):
        self.boot_id, self.actor, self.clock = boot_id, actor, clock
        self._lock = threading.Lock()
        self._logins = {}          # request_id -> record
        self._sessions = {}        # token -> record
        self.audit = []            # (time, action, request_id) — never holds secrets

    def _log(self, action, request_id):
        self.audit.append((self.clock(), action, request_id))
        del self.audit[:-200]

    def _expire(self):
        now = self.clock()
        for rid in [r for r, rec in self._logins.items() if rec["expires"] <= now]:
            del self._logins[rid]
        for tok in [t for t, rec in self._sessions.items() if rec["expires"] <= now]:
            del self._sessions[tok]

    def request(self, origin):
        with self._lock:
            self._expire()
            if len(self._logins) >= MAX_PENDING_LOGINS:
                raise ApiError(429, "RATE_LIMITED", "too many pending login requests")
            while True:
                rid = "%06d" % secrets.randbelow(10 ** 6)
                if rid not in self._logins:
                    break
            challenge = secrets.token_urlsafe(32)
            self._logins[rid] = {"challenge": challenge, "origin": origin, "state": "pending",
                                 "expires": self.clock() + LOGIN_TTL}
            self._log("login_requested", rid)
            return {"request_id": rid, "challenge": challenge, "expires_in": LOGIN_TTL}

    def pending(self):
        with self._lock:
            self._expire()
            return [{"request_id": rid, "origin": rec["origin"], "purpose": "open Delegate console",
                     "expires_in": int(rec["expires"] - self.clock())}
                    for rid, rec in self._logins.items() if rec["state"] == "pending"]

    def decide(self, request_id, approve):
        with self._lock:
            self._expire()
            rec = self._logins.get(request_id)
            if rec is None or rec["state"] != "pending":
                return False
            if approve:
                rec["state"] = "approved"
            else:
                del self._logins[request_id]
            self._log("login_approved" if approve else "login_denied", request_id)
            return True

    def claim(self, request_id, challenge, origin=None):
        with self._lock:
            self._expire()
            rec = self._logins.get(request_id)
            if rec is None or not isinstance(challenge, str) or not hmac.compare_digest(
                    rec["challenge"], challenge):
                raise ApiError(403, "LOGIN_REJECTED", "login request is unknown, expired or used")
            if origin is not None and rec["origin"] is not None and origin != rec["origin"]:
                raise ApiError(403, "LOGIN_REJECTED", "login origin mismatch")
            if rec["state"] != "approved":
                return None                               # still waiting for confirmation
            del self._logins[request_id]                  # single use
            token = secrets.token_urlsafe(32)
            self._sessions[token] = {"actor": self.actor, "boot": self.boot_id,
                                     "expires": self.clock() + SESSION_TTL}
            self._log("session_started", request_id)
            return {"session": token, "actor": self.actor, "boot": self.boot_id,
                    "expires_in": SESSION_TTL}

    def check(self, token):
        with self._lock:
            self._expire()
            rec = self._sessions.get(token or "")
            return rec["actor"] if rec else None

    def logout(self, token):
        with self._lock:
            return self._sessions.pop(token or "", None) is not None


# ---------------------------------------------------------------- team configuration file
class ConfigStore:
    """``delegate_config.json``: next team and presets. Versioned, replaced atomically.

    Running delegations use the role snapshot frozen in the database, never this file.
    """

    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _read(self):
        if not self.path.exists():
            return {"version": 0, "roles": None}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            # Named, so the page can say what is wrong instead of a bare 500. Saving the team
            # again with version 0 replaces the file (see ``save``).
            raise ApiError(500, "CONFIG_CORRUPT", "delegate_config.json cannot be read; "
                                                   "save the team again to replace it")
        return data

    def get(self):
        with self._lock:
            data = self._read()
        saved = data.get("roles") is not None
        roles = policy.normalize_roles(data["roles"]) if saved else policy.default_team()
        customs = data.get("presets") if isinstance(data.get("presets"), dict) else {}
        return {"version": data.get("version", 0), "saved": saved, "roles": roles,
                # the user's own presets follow the built-in ones, under a prefix no built-in key has
                "quota": data.get("quota", {}),
                "presets": dict(policy.builtin_presets(), **{"custom:" + k: v for k, v in sorted(customs.items())}),
                "models": policy.model_catalog(arena_models()),
                "verification": policy.verification_requirements(roles)}

    def quota_enabled(self, tool, fingerprint):
        """D6: off unless the user turned it on for exactly this tool and account."""
        if not fingerprint:
            return False
        with self._lock:
            try:
                return self._read().get("quota", {}).get("%s|%s" % (tool, fingerprint)) is True
            except ApiError:
                return False                # an unreadable file turns nothing on

    PRESETS_MAX = 12
    PRESET_NAME_MAX = 40

    def save(self, roles, expected_version, quota=None, preset=None):
        """``preset`` is ``("save", name, roles)`` or ``("delete", name)``: a preset of the user's
        own (P2). It holds values only, never slot ids, like the built-in ones (D24)."""
        snapshot = policy.normalize_roles(roles) if roles is not None else None
        kept = None
        if preset and preset[0] == "save":
            team = policy.normalize_roles(preset[2])
            kept = dict(team, Subagents=[{k: v for k, v in s.items() if k not in ("slot_id", "label")}
                                         for s in team["Subagents"]])
        with self._lock:
            try:
                data = self._read()
            except ApiError as exc:
                if exc.code != "CONFIG_CORRUPT" or expected_version != 0:
                    raise
                # The one way out that needs no shell: the damaged file is kept beside the
                # new one for a look, and the configuration starts again from nothing.
                try:
                    kept = self.path.with_name(self.path.name + ".corrupt")
                    shutil.copyfile(self.path, kept)
                    os.chmod(kept, 0o600)
                except OSError:
                    pass
                data = {"version": 0, "roles": None}
            if expected_version != data.get("version", 0):
                raise ApiError(409, "REVISION_CONFLICT", "configuration was changed elsewhere",
                               version=data.get("version", 0))
            switches = dict(data.get("quota", {}))
            if quota:
                key, on = quota
                if on:
                    switches[key] = True
                else:
                    switches.pop(key, None)
            customs = dict(data.get("presets")) if isinstance(data.get("presets"), dict) else {}
            if preset and preset[0] == "save":
                if preset[1] not in customs and len(customs) >= self.PRESETS_MAX:
                    raise ApiError(422, "PRESET_LIMIT", "at most %d presets can be saved" % self.PRESETS_MAX)
                customs[preset[1]] = kept
            elif preset:
                if preset[1] not in customs:
                    raise ApiError(404, "NOT_FOUND", "no such preset")
                del customs[preset[1]]
            data = {"version": data.get("version", 0) + 1,
                    "roles": snapshot if snapshot is not None else data.get("roles"), "quota": switches,
                    "presets": customs}
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        return self.get()


# ---------------------------------------------------------------- application
class App:
    def __init__(self, data_root, port=DEFAULT_PORT, adapters=None, call_timeout=600, readmit=True, review=False,
                 coordination=False, require_admission=True):
        self.adapters = dict(adapters or {})
        self.review = review                         # P2 acceptance; off unless started with --enable-review
        self.coordination = coordination             # P2 coordination; off unless started with --enable-coordination
        self.usage = HeaderUsage(self.adapters)      # header quota (D37): memory only, apart from §6.6
        self.call_timeout = call_timeout
        self.engine = None
        self.root = data_root if isinstance(data_root, DataRoot) else DataRoot(data_root)
        self.port = port
        self.boot_id = new_boot_id()
        self.stage = "locating"          # public startup stage
        self.ready = False
        self.error = None
        self.store = None
        self.sessions = SessionManager(self.boot_id)
        self.restart = threading.Event()              # set once a restart was accepted
        self.require_admission = require_admission   # False: a tier nobody has checked may be launched (v5.25)
        self.readmit = readmit                        # D38: re-check what a CLI update took away
        self.readmission = {}                         # tool -> {state, from, to, models, ...}; memory only
        self._readmit_thread = None
        self._readmit_guard = threading.Lock()
        self._readmit_busy = False                    # a thread is planning or running checks
        self._readmit_more = None                     # D74: cause of a request that arrived meanwhile
        self._readmit_tried = set()                   # (tool, version, exe, access, model) started in this run
        self.on_restart = None                        # main() wires this to its shutdown
        self.config = ConfigStore(self.root.config_path)
        self.httpd = None
        self.control = None
        self.sidecar = None

    # -- startup (§11.1) ------------------------------------------------
    def start(self):
        self.root.prepare()
        self.stage = "taking_ownership"
        self.root.acquire_lock()                      # before port, migration, recovery
        try:
            self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        except OSError:
            self.root.release_lock()
            raise
        self.httpd.daemon_threads = True
        self.httpd.app = self
        self.port = self.httpd.server_address[1]
        for adapter in self.adapters.values():
            if hasattr(adapter, "deny_ports"):
                ports = [p for p in (getattr(adapter, "deny_ports", ()) or ()) if isinstance(p, int) and p > 0]
                if self.port not in ports:
                    ports.append(self.port)
                adapter.deny_ports = ports
        try:
            self.root.bind_owner()
            self.control = ControlChannel(self)
            self.control.start()
            self._http_started = True
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
            self.stage = "recovering"
            # P2 acceptance needs the second schema segment (cancel targets, edge waivers). It is
            # installed only by a service started with reviews on; a P1 service reads such a
            # database as it is and never looks at the added columns.
            # Coordination keeps its rounds and suggestions in the same segment.
            self.store = Store.open(self.root.db_path, target=2 if (self.review or self.coordination) else 1)
            self.engine = Engine(self.store, self.root.path / "runs", self.adapters, self.boot_id,
                                 call_timeout=self.call_timeout, review=self.review,
                                 coordination=self.coordination,
                                 require_admission=self.require_admission)
            self.sidecar = Sidecar(self.engine, self.root.path, self.config)
            self.engine.quota_witness = self.sidecar.witness_quota
            self.sidecar.recover()
            self._carry_over_admissions()
            admin.finish_deletions(self.engine)        # continue registered clean-ups first
            self.recovery = self.engine.recover()      # before any business request
            self.engine.tick_all()
            self.stage = "ready"
            self.ready = True
            self._start_readmission()
        except (InstanceError, StoreError) as exc:
            # Stay up for diagnostics only; no business request is served.
            self._block(exc.code)
        except Exception:
            # A damaged database, a bug in recovery: anything unforeseen. Dying here would
            # leave the launcher with a process that vanished and no reason. Stay up,
            # blocked, with the cause in the log and the code on /api/status.
            self.log_error("startup")
            self._block("STARTUP_FAILED")
        return self

    # -- admissions follow a changed account key (D56) --------------------
    def _carry_over_admissions(self):
        """Before the first capability check. Never fails the start: a tool whose rows
        could not be carried is simply unadmitted, as it would be without this step."""
        for tool, adapter in self.adapters.items():
            try:
                with self.engine.lock:
                    written = admission.carry_over(self.store.conn, adapter)
                if written:
                    sys.stderr.write("[%s] carried %d admission rows of %s to its login-bound key\n" % (
                        time.strftime("%Y-%m-%d %H:%M:%S"), written, tool))
                    sys.stderr.flush()
            except Exception:
                self.log_error("admission carry-over")

    # -- re-admission after a CLI update (D38) ---------------------------
    _readmit_stop = False

    def _start_readmission(self, cause="update"):
        """A CLI that updated itself has no capability rows for its new build, so the team
        cannot be used until the owner runs the admission again in a terminal. Do that
        here, once per build and model, for exactly what the previous build was verified
        for. Called when the service starts and, D74, whenever a team is saved: a team
        may name a model nobody was using when the build changed. Planning never fails
        the caller; the checks run on their own thread, one run at a time. A request
        that arrives during a run is planned when that run ends."""
        if not self.readmit or not self.ready:
            return
        with self._readmit_guard:
            if self._readmit_busy:
                self._readmit_more = cause
                return
            plans = self._plan_readmission(cause)
            if not plans:
                return
            self._readmit_busy = True
            self._readmit_thread = threading.Thread(target=self._readmit_loop, args=(plans,), daemon=True)
            self._readmit_thread.start()

    def _plan_readmission(self, cause):
        plans = []
        try:
            team = self.config.get()["roles"]
            for tool, adapter in self.adapters.items():
                with self.engine.lock:
                    plan = admission.readmit_plan(self.store.conn, adapter, team,
                                                  self.root.path / "adapters" / (tool + ".accepted.json"))
                if not plan:
                    continue
                # Checks that ended without a row (the CLI changed under them, or they broke)
                # would otherwise start again with every save.
                fp = adapter.fingerprint()
                key = lambda access, m: (tool, fp["version"], fp["exe_fingerprint"], access, m)
                plan["text_only"] = [m for m in plan["text_only"] if key("text_only", m) not in self._readmit_tried]
                plan["read_files"] = [m for m in plan["read_files"] if m in plan["text_only"]]
                if not plan["text_only"]:
                    continue
                self._readmit_tried.update(key("text_only", m) for m in plan["text_only"])
                plans.append((adapter, plan))
                self.readmission[tool] = {"state": "pending", "cause": cause, "from": plan["from"],
                                          "to": plan["to"], "models": plan["text_only"], "granted": None,
                                          "error": None}
        except Exception:
            self.log_error("readmission plan")
        return plans

    def _readmit_loop(self, plans):
        while True:
            try:
                self._run_readmission(plans)
            except Exception:
                self.log_error("readmission run")
            with self._readmit_guard:
                cause, self._readmit_more = self._readmit_more, None
                plans = self._plan_readmission(cause) if cause and not self._readmit_stop else []
                if not plans:
                    self._readmit_busy = False
                    return

    def _run_readmission(self, plans):
        for adapter, plan in plans:
            view = self.readmission[adapter.tool]
            if self._readmit_stop:
                view.update(state="failed", error="stopped")
                continue
            view["state"] = "running"
            def settle(tool=adapter.tool, models=tuple(plan["text_only"])):
                if self._readmit_stop:
                    return
                try:
                    self.engine.refresh_fingerprints([tool])
                    for model in models:               # D74: other models of the tool were not checked
                        for access in ("text_only", "read_files"):
                            self.engine.clear_stale_capability(tool, access, model)
                    self.engine.tick_all()             # calls that waited on this capability
                except Exception:
                    self.log_error("readmission tick")
            try:
                granted = admission.readmit(self.root.path, self.root.db_path, adapter, plan,
                                            log=lambda *_a, **_k: None, after_text=settle)
                missing = [m for m in plan["text_only"] if m not in granted["text_only"]]
                view.update(state="failed" if missing else "done", granted=granted,
                            error="checks_failed" if missing else None)
            except admission.AdmissionChanged:
                view.update(state="failed", error="changed_during_checks")
            except Exception:
                self.log_error("readmission %s" % adapter.tool)
                view.update(state="failed", error="internal")
            if self._readmit_stop:
                return
            settle()

    def _block(self, code):
        if self.httpd and not getattr(self, "_http_started", False):
            self._http_started = True
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.ready = False
        self.error = code
        self.stage = "blocked"

    def log_error(self, where):
        """One block on stderr for a failure nobody planned for; the launcher keeps
        stderr in the service log. ``where`` names the place only: no query string,
        header or request body ever goes in."""
        sys.stderr.write("[%s] internal error in %s\n%s\n" % (
            time.strftime("%Y-%m-%d %H:%M:%S"), where, traceback.format_exc().rstrip()))
        sys.stderr.flush()

    def stop(self):
        self.ready = False
        self.stage = "stopping"
        self._readmit_stop = True                     # no further tool or tier is started
        if self.engine:
            with self.engine.lock:                    # under the lock every launch is registered under
                self.engine.closed = True             # prevent in-flight sidecar threads from sending GO (N-13)
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self.control:
            self.control.stop()
        if self.sidecar:
            self.sidecar.shutdown()
        if self.engine:
            self.engine.shutdown()
        if self.store:
            # A stream or call thread that is inside the store holds the engine lock.
            # Wait for it: closing the connection under it fails that thread mid-query.
            if self.engine:
                with self.engine.lock:
                    self.store.close()
            else:
                self.store.close()
        self.root.release_lock()                      # last step

    @property
    def allowed_hosts(self):
        return {"127.0.0.1:%d" % self.port, "localhost:%d" % self.port}

    @property
    def allowed_origins(self):
        return {"http://" + h for h in self.allowed_hosts}

    # -- business views ---------------------------------------------------
    def _admission_command(self, adapter, team, access="text_only"):
        """Terminal command that admits every team model of a real tool; None when
        the tool is probed from the page or the team does not use it. It names all
        models and accepted tools, because a run replaces the accepted list.
        For ``read_files`` (M5241-001) it names the models of the tool's Subagent slots,
        the only roles that read files, and no accepted tools: a read-tier run leaves
        that list alone. None when the tool declares no read tier."""
        if not getattr(adapter, "admission_only", False):
            return None
        read = access == "read_files"
        if read and "read_files" not in adapter.probe_access:
            return None
        models = sorted({r["model"] for path, r in policy.iter_roles(team) if r["tool"] == adapter.tool
                         and (not read or path.startswith("Subagents"))})
        if not models:
            return None
        argv = [sys.executable, "-B", "-m", "delegate.delegate_admission", "--data-root", str(self.root.path),
                "--tool", adapter.tool, "--models", ",".join(models)]
        if read:
            argv += ["--access", "read_files"]
        elif adapter.accepted_tools:
            argv += ["--accept-tools", ",".join(sorted(adapter.accepted_tools))]
        return "cd %s && %s" % (shlex.quote(str(Path(__file__).resolve().parent.parent)), shlex.join(argv))

    def approval_quota(self, actor, did):
        """The quota reading of each tool a plan waiting for approval would call, with the
        credential the approval hands back (§6.6, M51512-002). Its own route and not part of
        the snapshot: reading the account key can mean computing a fingerprint, which the
        snapshot, read under the engine lock by every open page, must never wait for."""
        with self.engine.lock:
            row = self.engine._row(did)
            tools = self.engine.called_tools(row) if row["status"] == "awaiting_approval" else []
        return {"quota_views": self.sidecar.approval_quota(actor, tools)}

    def capabilities(self):
        # Use current credentials for both the tool list and the team's readiness,
        # even if the login changed since the last preflight.
        self.engine.refresh_fingerprints()
        team = self.config.get()["roles"]
        tools = []
        for t in policy.KNOWN_TOOLS:
            a = self.adapters.get(t)
            granted = set()
            if a:
                fp = self.engine._fingerprint(a)
                team_models = {r["model"] for _, r in policy.iter_roles(team) if r["tool"] == t}
                team_hashes = {policy.digest({"model": m}) for m in team_models}
                with self.engine.lock:
                    rows = self.store.conn.execute(
                        "SELECT access, model_scope_hash, state FROM delegate_capabilities WHERE tool=? AND "
                        "version=? AND exe_fingerprint=? AND flags_hash=? AND config_fingerprint=?",
                        (t, fp["version"], fp["exe_fingerprint"], fp["flags_hash"],
                         fp["config_fingerprint"])).fetchall()
                    verified_by_acc = {}
                    stale_by_acc = {}
                    for r in rows:
                        if r["state"] == "verified":
                            verified_by_acc.setdefault(r["access"], set()).add(r["model_scope_hash"])
                        elif r["state"] == "stale":
                            stale_by_acc.setdefault(r["access"], set()).add(r["model_scope_hash"])
                    for (st_t, acc, st_m) in self.engine.stale_caps:
                        if st_t == t:
                            mhash = policy.digest({"model": st_m})
                            if mhash not in verified_by_acc.get(acc, ()):
                                stale_by_acc.setdefault(acc, set()).add(mhash)
                    for acc in a.verified:
                        if team_hashes:
                            if any(h not in stale_by_acc.get(acc, ()) for h in team_hashes):
                                granted.add(acc)
                        elif not stale_by_acc.get(acc):
                            granted.add(acc)
                    if a.probe_access:
                        for acc, vhashes in verified_by_acc.items():
                            if vhashes - stale_by_acc.get(acc, set()):
                                granted.add(acc)
            tools.append({"tool": t, "formal": t in policy.FORMAL_TOOLS,
                          "state": "verified" if granted else "unverified",
                          "reason": None if granted else "adapter_not_admitted",
                          "capabilities": sorted(granted),
                          "probe_access": sorted(a.probe_access) if a else [],
                          "admission_only": bool(getattr(a, "admission_only", False)),
                          "admission_command": self._admission_command(a, team),
                          "admission_command_read": self._admission_command(a, team, "read_files"),
                          "readmission": self.readmission.get(t),
                          "quota": self.sidecar.quota_view(t),
                          "model_evidence": bool(a and a.model_evidence),
                          "test_only": bool(a and a.test_only)})
        with self.engine.lock:
            active = self.engine._active_count()
        unmet_copy = self.engine.unmet_capabilities(team, "off", "copy")
        unmet_text = self.engine.unmet_capabilities(team, "off", "text")
        modes = [m for m, u in (("copy", unmet_copy), ("text", unmet_text)) if not u]
        unverified = {m: self.engine.unverified_capabilities(team, "off", m) for m in ("copy", "text")}
        return {"phase": PHASE, "spec_version": SPEC_VERSION, "tools": tools,
                "test_mode": any(a.test_only for a in self.adapters.values()),
                "can_create": bool(modes), "read_modes": modes, "unmet": unmet_text,
                # ``unmet`` is the text mode only (it decides can_create). The matrix on the
                # settings page needs to know what each mode still lacks.
                "unmet_by_mode": {"copy": unmet_copy, "text": unmet_text},
                # v5.25: what may run without a check on record. Empty when admission is required.
                "require_admission": bool(self.require_admission),
                "unverified": unverified["text"], "unverified_by_mode": unverified,
                "patterns": policy.pattern_catalog(PHASE, team, coordination=bool(self.coordination),
                                                   offered=self.engine.offered_patterns()),
                # P2 acceptance is offered only by a service started with --enable-review
                "review_modes": ["off", "writes_only", "strict"] if self.review else ["off"],
                # P2 coordination can be switched on at approval only by a service started with --enable-coordination
                "coordination": bool(self.coordination),
                # v6.3: a plan can say whether tasks may be added later and how many. The page asks
                # before sending the two keys, since a service older than this refuses them.
                "append_settings": bool(self.coordination),
                "concurrency": {"limit": 4, "active": active}}

    def delegations(self, query):
        try:
            limit = int(query.get("limit", 50))
        except ValueError:
            raise ApiError(400, "BAD_REQUEST", "limit must be an integer")
        if limit < 1 or limit > 200:
            raise ApiError(400, "BAD_REQUEST", "limit out of range")
        before = None
        if query.get("before"):                       # the ``next`` of the page before: created_at~id
            stamp, _, last = query["before"].partition("~")
            try:
                before = (float(stamp), last)
            except ValueError:
                raise ApiError(400, "BAD_REQUEST", "before is not a cursor from this list")
            if not last:
                raise ApiError(400, "BAD_REQUEST", "before is not a cursor from this list")
        with self.engine.lock:
            rows = self.store.list_delegations(limit=limit + 1, before=before, status=query.get("status"),
                                               pattern=query.get("pattern"),
                                               active=query.get("active") in ("1", "true"))
        more, rows = len(rows) > limit, rows[:limit]
        for r in rows:
            r["title"] = display_title(r["goal"], r.pop("scope_json"))
        return {"items": rows, "next": "%r~%s" % (rows[-1]["created_at"], rows[-1]["id"]) if more else None}

    def request_restart(self):
        """Restart from the page. Refused while any call or probe is in flight:
        a restart ends them and they stay on the bill."""
        with self.engine.lock:
            busy = self.engine._active_count()
            if not busy:
                # Every claim commits under this lock, so check and switch are one step:
                # nothing can be accepted, started and then killed between this answer and
                # the stop that follows it.
                self.ready = False
                self.stage = "restarting"
                self.engine.closed = True
        if busy:
            raise ApiError(409, "STATE_NOT_ALLOWED", "calls are in flight; wait for them or interrupt first",
                           active=busy)
        self.restart.set()
        if self.on_restart:
            threading.Timer(0.3, self.on_restart).start()      # after this response is on the wire
        return {"restarting": True, "boot": self.boot_id}


# ---------------------------------------------------------------- protected local channel
class ControlChannel:
    """Unix socket inside the data root (mode 0600). The launcher uses it to
    show and confirm login requests. It carries no business data."""

    def __init__(self, app):
        self.app = app
        self.path = str(app.root.control_path)
        self.server = None

    def start(self):
        if os.path.exists(self.path):
            os.unlink(self.path)            # stale socket; we hold the instance lock
        app = self.app

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline(4096)
                try:
                    msg = json.loads(line or b"{}")
                    op = msg.get("op")
                    if op == "pending":
                        out = {"ok": True, "pending": app.sessions.pending()}
                    elif op in ("approve", "deny"):
                        out = {"ok": app.sessions.decide(str(msg.get("id")), op == "approve")}
                    elif op == "status":
                        out = {"ok": True, "stage": app.stage, "port": app.port, "boot": app.boot_id}
                    else:
                        out = {"ok": False, "error": "unknown_op"}
                except ValueError:
                    out = {"ok": False, "error": "bad_request"}
                self.wfile.write(json.dumps(out).encode() + b"\n")

        old = os.umask(0o177)
        try:
            self.server = socketserver.ThreadingUnixStreamServer(self.path, H)
        finally:
            os.umask(old)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        if os.path.exists(self.path):
            os.unlink(self.path)


def control_call(data_root, message, timeout=3):
    path = str(DataRoot(data_root).control_path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(path)
        s.sendall(json.dumps(message).encode() + b"\n")
        return json.loads(s.makefile().readline())


# ---------------------------------------------------------------- HTTP
PUBLIC_POST = {"/api/session/request", "/api/session/claim"}
# The page loads its own two scripts and one stylesheet, draws with the DOM and never
# builds markup from data. This makes the browser hold it to that: nothing inline, nothing
# from elsewhere, no framing. ``data:`` is for the icon embedded in the page.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class Handler(BaseHTTPRequestHandler):
    server_version = "Delegate"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):       # request lines may hold local paths; keep quiet
        pass

    @property
    def app(self):
        return self.server.app

    # -- helpers ----------------------------------------------------------
    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def _send(self, status, body, content_type="application/json; charset=utf-8", close=False, csp=None):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self._headers_sent = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", csp or CSP)
        self.send_header("X-Frame-Options", "DENY")
        if close or self.close_connection:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _fail(self, exc):
        # Always close the connection on error if the body was not consumed (prevents HTTP/1.1 desync, R-05).
        must_close = (self.command == "POST" and not getattr(self, "_body_read", False)) or exc.status >= 400
        if must_close:
            self.close_connection = True
        self._send(exc.status, {"error": {"code": exc.code, "message": str(exc),
                                          "details": exc.details}}, close=must_close)

    def _token(self):
        header = self.headers.get("Authorization", "")
        return header[7:] if header.startswith("Bearer ") else None

    def _guard(self, write):
        """Host, Origin and query-string rules shared by every request."""
        self._body_read = False
        self._headers_sent = False
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            raise ApiError(400, "BAD_REQUEST", "Transfer-Encoding is not supported")
        if self.headers.get("Host") not in self.app.allowed_hosts:
            raise ApiError(403, "FORBIDDEN", "unexpected Host")
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.app.allowed_origins:
            raise ApiError(403, "FORBIDDEN", "cross-origin request")
        if write and origin is None:
            raise ApiError(403, "FORBIDDEN", "write requests need a same-origin Origin")
        parts = urlsplit(self.path)
        query = {}
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            if key.lower() in ("token", "session", "access_token", "authorization"):
                raise ApiError(400, "BAD_REQUEST", "credentials are not accepted in the URL")
            query[key] = value
        return parts.path, query

    def _require_session(self):
        if not self.app.ready:
            raise ApiError(503, "NOT_READY", "service is starting", stage=self.app.stage)
        actor = self.app.sessions.check(self._token())
        if actor is None:
            raise ApiError(401, "UNAUTHENTICATED", "missing or expired session")
        return actor

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "BAD_REQUEST", "invalid Content-Length")
        if length < 0 or length > MAX_BODY:
            raise ApiError(400, "BAD_REQUEST", "request body size invalid")
        raw = self.rfile.read(length) if length else b"{}"
        self._body_read = True
        try:
            data = json.loads(raw)
        except ValueError:
            raise ApiError(400, "BAD_REQUEST", "body is not JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "BAD_REQUEST", "body must be a JSON object")
        if "actor" in data:
            raise ApiError(400, "BAD_REQUEST", "identity cannot be set in the request body")
        return data

    def _run(self, fn, write):
        try:
            path, query = self._guard(write)
            fn(path, query)
        except ApiError as exc:
            if not getattr(self, "_headers_sent", False):
                self._fail(exc)
        except policy.PolicyError as exc:
            if not getattr(self, "_headers_sent", False):
                self._fail(ApiError(exc.status, exc.code, str(exc), **exc.details))
        except Exception:
            self.close_connection = True
            self.app.log_error("%s %s" % (self.command, urlsplit(self.path).path))
            if not getattr(self, "_headers_sent", False):
                self._fail(ApiError(500, "INTERNAL_ERROR", "internal server error"))

    # -- routes -----------------------------------------------------------
    def do_GET(self):
        self._run(self._get, write=False)

    def do_POST(self):
        self._run(self._post, write=True)

    def _get(self, path, query):
        app = self.app
        if path == "/":
            return self._send(200, (STATIC_DIR / "delegate.html").read_bytes(),
                              "text/html; charset=utf-8")
        if path.startswith("/static/"):
            name = path[len("/static/"):]
            if name not in STATIC_FILES:
                raise ApiError(404, "NOT_FOUND", "no such file")
            return self._send(200, (STATIC_DIR / name).read_bytes(), STATIC_FILES[name])
        if path == "/api/docs":              # public: which local documents the header may link to
            return self._send(200, {"docs": docs.index()})
        if path.startswith("/docs/"):        # public, read-only, with a policy of its own (delegate_docs)
            found = docs.resolve(path[len("/docs/"):])
            if not found:
                raise ApiError(404, "NOT_FOUND", "no such file")
            body = found[0].read_bytes()
            return self._send(200, body, found[1],
                              csp=docs.policy(body if found[1].startswith("text/html") else None))
        if path == "/api/status":            # public: startup stage only, no business data
            status = {"stage": app.stage, "ready": app.ready, "boot": app.boot_id}
            if app.error:                    # why it is blocked; a code only, never a path or a message
                status["error"] = app.error
            return self._send(200, status)
        actor = self._require_session()
        if path == "/api/delegate/capabilities":
            return self._send(200, app.capabilities())
        if path == "/api/delegate/config":
            return self._send(200, app.config.get())
        if path == "/api/delegate/usage":
            return self._send(200, app.usage.read(force=query.get("refresh") == "1"))
        if path == "/api/delegations":
            return self._send(200, app.delegations(query))
        if path == "/api/delegate/probes":
            return self._send(200, app.sidecar.probes())
        parts = path.split("/")
        if len(parts) == 5 and parts[:4] == ["", "api", "delegate", "probes"] and parts[4]:
            return self._send(200, app.sidecar.probes(parts[4]))
        did, rest = self._delegation_path(path)
        if did and rest == ["trace"]:
            return self._send(200, trace.overview(app.engine, did))
        if did and len(rest) == 3 and rest[0] == "trace":
            return self._send(200, trace.content(app.engine, did, rest[1], rest[2]))
        if did and rest == ["delete-preview"]:
            return self._send(200, admin.delete_preview(app.engine, did, query.get("mode", "purge_files")))
        if did and rest == []:
            return self._send(200, app.engine.snapshot(did))
        if did and rest == ["quota"]:
            return self._send(200, app.approval_quota(actor, did))
        if did and rest == ["coordination"]:
            return self._send(200, app.engine.coordination_log(did, query.get("after"), query.get("limit", 20)))
        if len(parts) == 5 and parts[:4] == ["", "api", "delegate", "stream"] and parts[4]:
            return self._stream(parts[4], query.get("after", ""))
        if did and len(rest) == 2 and rest[0] == "artifacts":
            try:
                start = int(query.get("start", 0))
                end = int(query["end"]) if "end" in query else None
            except ValueError:
                raise ApiError(400, "BAD_REQUEST", "artifact range must be integer")
            return self._send(200, app.engine.artifact(did, rest[1], start, end))
        raise ApiError(404, "NOT_FOUND", "no such resource")

    def _stream(self, did, after):
        """Server-sent state events (§10). Ids are ``boot:seq``. A cursor from
        another boot or beyond the log gets a ``reset`` frame: take a snapshot."""
        app, engine = self.app, self.app.engine
        last, _ = engine.events_after(did, 1 << 60)              # 404 for an unknown id
        boot, _, seq = after.partition(":")
        self._headers_sent = True
        self.connection.settimeout(None)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def frame(text):
            self.wfile.write(text.encode("utf-8"))
            self.wfile.flush()
        try:
            if boot != app.boot_id or not seq.isdigit() or int(seq) > last:
                return frame('event: reset\ndata: {"reason":"cursor_invalid"}\n\n')
            cursor, idle, token = int(seq), 0, self._token()
            while app.ready and app.sessions.check(token):
                try:
                    last, rows = engine.events_after(did, cursor)
                except policy.PolicyError:
                    return frame('event: reset\ndata: {"reason":"not_found"}\n\n')
                for r in rows:
                    data = dict(json.loads(r["payload_json"]), delegation_id=did, epoch=r["epoch"], seq=r["seq"])
                    frame("id: %s:%d\nevent: %s\ndata: %s\n\n" % (
                        app.boot_id, r["seq"], r["kind"], json.dumps(data, ensure_ascii=False)))
                    cursor = r["seq"]
                if rows:
                    idle = 0
                    continue
                try:
                    if engine.status(did) in ("done", "failed", "canceled"):
                        return                                           # terminal state delivered
                except policy.PolicyError:
                    return frame('event: reset\ndata: {"reason":"not_found"}\n\n')
                idle += 1
                if idle % 40 == 0:
                    frame(": keep-alive\n\n")                        # comment, takes no sequence number
                time.sleep(0.25)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        except sqlite3.ProgrammingError:
            if app.ready:                    # otherwise: the service stopped while this stream waited
                raise

    @staticmethod
    def _delegation_path(path):
        parts = path.split("/")
        if (len(parts) >= 4 and parts[:3] == ["", "api", "delegate"] and parts[3][:1] == "D"
                and parts[3][1:].isalnum()):
            return parts[3], parts[4:]
        return None, None

    def _post(self, path, query):
        app = self.app
        if path in PUBLIC_POST:
            if not app.ready:
                raise ApiError(503, "NOT_READY", "service is starting", stage=app.stage)
            body = self._body()
            if path == "/api/session/request":
                return self._send(200, app.sessions.request(self.headers.get("Origin")))
            result = app.sessions.claim(str(body.get("request_id")), body.get("challenge"),
                                        origin=self.headers.get("Origin"))
            if result is None:
                return self._send(202, {"state": "pending"})
            return self._send(200, result)
        actor = self._require_session()
        body = self._body()
        if path == "/api/session/logout":
            app.sessions.logout(self._token())
            return self._send(200, {"ok": True})
        if path == "/api/delegate/config":
            version = body.get("version")
            if isinstance(version, bool) or not isinstance(version, int):
                raise ApiError(400, "BAD_REQUEST", "version is required")
            quota = None
            disable_tool = None
            if "quota" in body:                       # {"tool": ..., "enabled": bool}, current account only
                q = body["quota"]
                if not isinstance(q, dict) or not isinstance(q.get("tool"), str) or not isinstance(q.get("enabled"), bool):
                    raise ApiError(400, "BAD_REQUEST", "quota needs string tool and bool enabled")
                adapter = app.adapters.get(q["tool"])
                if adapter is None or not adapter.quota_source or not getattr(adapter, "has_stable_account_id", False):
                    raise ApiError(422, "QUOTA_UNSUPPORTED", "stable account identification or quota source unavailable")
                fp = app.sidecar._fingerprint(q["tool"])
                if fp is None:
                    raise ApiError(422, "QUOTA_UNSUPPORTED", "no account is known for this tool")
                quota = ("%s|%s" % (q["tool"], fp), q["enabled"])
                if not q["enabled"]:
                    disable_tool = q["tool"]
            reset = body.get("reset") is True and version == 0      # start the file again from the default team
            preset = None
            if "preset" in body:                      # {"action": "save" | "delete", "name": ..., "roles": ...}
                p = body["preset"]
                name = " ".join(p["name"].split()) if isinstance(p, dict) and isinstance(p.get("name"), str) else ""
                if (not isinstance(p, dict) or p.get("action") not in ("save", "delete") or not name
                        or len(name) > ConfigStore.PRESET_NAME_MAX or any(ord(ch) < 32 for ch in name)):
                    raise ApiError(400, "BAD_REQUEST", "preset needs an action and a name of 1 to %d characters"
                                   % ConfigStore.PRESET_NAME_MAX)
                if p["action"] == "save" and not isinstance(p.get("roles"), dict):
                    raise ApiError(400, "BAD_REQUEST", "a preset to save needs roles")
                preset = ("save", name, p["roles"]) if p["action"] == "save" else ("delete", name)
            if "roles" not in body and quota is None and not reset and preset is None:
                raise ApiError(400, "BAD_REQUEST", "nothing to save")
            saved = app.config.save(body.get("roles"), version, quota, preset)
            if "roles" in body or reset:
                app._start_readmission("team")        # D74: the new team may name a model this build lacks
            if disable_tool:
                app.sidecar.cancel_quota_read(disable_tool)
            return self._send(200, saved)
        engine = app.engine
        key = self.headers.get("Idempotency-Key")
        if path == "/api/delegate/preflight":
            return self._send(200, engine.preflight(actor, body, app.config.get()["roles"], app.root.path))
        if path == "/api/delegate":
            status, out = engine.create_delegation(actor, key, body)
            return self._send(status, out)
        side = app.sidecar
        if path == "/api/delegate/probes":
            status, out = side.start_probe(actor, key, body)
            return self._send(status, out)
        parts = path.split("/")
        if len(parts) == 6 and parts[:4] == ["", "api", "delegate", "probes"] and parts[5] in ("cancel", "recheck"):
            return self._send(200, side.cancel_probe(parts[4]) if parts[5] == "cancel" else side.recheck_probe(parts[4]))
        if path == "/api/service/restart":
            return self._send(202, app.request_restart())
        if path == "/api/delegate/quota/refresh":
            status, out = side.refresh_quota(actor, key, body)
            return self._send(status, out)
        if len(parts) == 7 and parts[:5] == ["", "api", "delegate", "quota", "reads"] and parts[6] == "recheck":
            return self._send(200, side.recheck_read(parts[5]))
        did, rest = self._delegation_path(path)
        if did and rest == ["clone"]:
            return self._send(200, admin.clone(engine, did))
        if did and rest in (["recheck"], ["delete"]):
            body["_key"] = key
            status, out = (admin.recheck if rest == ["recheck"] else admin.delete)(engine, actor, did, body)
            return self._send(status, out)
        actions = {("plan", "preview"): engine.plan_preview, ("approve",): engine.approve,
                   ("reject",): engine.reject, ("cancel",): engine.cancel,
                   ("interrupt",): engine.interrupt, ("resume",): engine.resume,
                   ("synthesize",): engine.synthesize, ("finish-failed",): engine.finish_failed,
                   ("retry-synthesis",): engine.retry_synthesis, ("budget",): engine.budget,
                   ("rebind",): engine.rebind, ("title",): engine.rename,
                   ("coordination", "discard"): engine.coordination_discard}
        task_actions = {"retry": engine.retry, "decide": engine.decide, "review-again": engine.review_again,
                        "cancel": engine.cancel_task, "skip": engine.skip_task, "waive-edge": engine.waive_edge}
        if did and len(rest) == 3 and rest[0] == "task" and rest[2] in task_actions:
            body["_key"] = key
            status, out = task_actions[rest[2]](actor, did, rest[1], body)
            return self._send(status, out)
        if did and tuple(rest) in actions:
            body["_key"] = key
            status, out = actions[tuple(rest)](actor, did, body)
            return self._send(status, out)
        raise ApiError(404, "NOT_FOUND", "no such resource")


# ---------------------------------------------------------------- entry point
def default_data_root():
    return Path.home() / "Library" / "Application Support" / "AI Arena Delegate"


def main(argv=None):
    parser = argparse.ArgumentParser(description="AI Arena Delegate service")
    parser.add_argument("--data-root", default=os.environ.get("DELEGATE_DATA_ROOT"))
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--fake-cli", metavar="SCRIPT",
                        help="TEST ONLY: route the three formal tools to a scripted stand-in CLI. "
                             "No model is called and nothing it produces proves a real tool.")
    parser.add_argument("--fake-scenario", metavar="JSON", help="TEST ONLY: scenario file for --fake-cli")
    parser.add_argument("--enable-review", action="store_true",
                        help="EXPERIMENTAL: P2 acceptance (review policies strict and writes_only). "
                             "Not release-gated; off unless given. Delegate.app gives it.")
    parser.add_argument("--enable-coordination", action="store_true",
                        help="EXPERIMENTAL: P2 dynamic coordination (the Orchestrator may be asked for advice "
                             "while a delegation runs). Not release-gated; off unless given. Delegate.app gives it.")
    parser.add_argument("--fake-unverified", action="store_true",
                        help="with --fake-cli: start the stand-in tools with no admission on record")
    parser.add_argument("--require-admission", action="store_true",
                        help="refuse to launch a tool, model and tier that has no passed admission on record "
                             "(the rule before v5.25). Off: such a tier runs and is shown as unchecked.")
    parser.add_argument("--readmit", action="store_true",
                        help="re-run the admission checks when a CLI was updated (D38); real model calls. "
                             "Implied by --require-admission.")
    parser.add_argument("--no-readmit", action="store_true",
                        help="never re-run the admission checks by itself, also under --require-admission")
    args = parser.parse_args(argv)
    adapters = {}
    if args.fake_cli:
        command = [sys.executable, "-B", os.path.abspath(args.fake_cli)]
        if args.fake_scenario:
            command.append(os.path.abspath(args.fake_scenario))
        adapters = {t: FakeAdapter(t, command, preverified=not args.fake_unverified) for t in policy.FORMAL_TOOLS}
    root = DataRoot(args.data_root or default_data_root())
    if not args.fake_cli:
        from .delegate_adapters import installed_adapters
        adapters = installed_adapters(deny_sockets=[root.path], deny_ports=[8765, args.port],
                                      config_dir=root.path / "adapters")
    app = App(root, args.port, adapters=adapters, readmit=(args.readmit or args.require_admission) and not args.no_readmit,
              review=args.enable_review, coordination=args.enable_coordination,
              require_admission=args.require_admission)
    try:
        app.start()
    except InstanceError as exc:
        print("cannot start: %s (%s)" % (exc, exc.code), file=sys.stderr)
        return 2
    except OSError as exc:
        print("cannot listen on 127.0.0.1:%d: %s. Choose another port with --port."
              % (args.port, exc), file=sys.stderr)
        return 3
    print("Delegate %s on http://127.0.0.1:%d  stage=%s" % (SPEC_VERSION, app.port, app.stage))
    done = threading.Event()
    app.on_restart = done.set
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: done.set())
    done.wait()
    app.stop()
    if app.restart.is_set() and argv is None:
        # Same process id, so a launcher that started this service keeps its child.
        sys.stdout.flush(); sys.stderr.flush()
        os.execv(sys.executable, [sys.executable, "-B", "-m", "delegate.delegate_server", *sys.argv[1:]])
    return 0


if __name__ == "__main__":
    sys.exit(main())
