"""Real CLI adapters (spec §6.2). Text-only tier: every local tool is switched
off by the CLI's own flags AND the process tree runs inside an OS sandbox that
cannot read user files, write outside its call directory or reach loopback.

Each call gets its own HOME, TMPDIR and working directory. Only the minimum
credential file is copied in (mode 0600) and it is removed when the process
is reaped. Nothing here logs, returns or stores a credential.

An adapter starts with no verified access. Access is granted only by
``delegate_admission`` after its checks pass on this machine.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .delegate_runner import Adapter, QuotaError, child_env, sandboxed, PromptTooLarge


def _sha12(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()[:12]


def _project(src, dst):
    """Copy one credential file. No hard link, no symlink, never written back."""
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    os.chmod(dst, 0o600)


NON_SECRET_JSON_KEYS = frozenset((
    "account_id", "auth_provider_x509_cert_url", "auth_uri", "client_id",
    "client_x509_cert_url", "email", "expiry", "expiry_date", "issuer",
    "project_id", "quota_project_id", "redirect_uris", "scope", "scopes",
    "token_type", "token_uri", "type", "universe_domain", "username",
))


def _is_public_metadata_value(val):
    low = val.lower()
    if low.startswith(("http://", "https://")):
        # A URL is public only when it carries nothing but a place: no user, query or fragment (M5163-001).
        return not any(ch in val for ch in "?#@")
    if low.endswith(".apps.googleusercontent.com") and "/" not in low:
        return True
    return False


def _extract_tokens(raw_text):
    """Extract candidate secret tokens (>=16 non-space chars) in memory only for echo detection.
    Public OAuth URLs and non-secret metadata fields are excluded to prevent false-positive scrubbing (D46);
    a URL with a user, a query or a fragment is kept, and so is text that is not JSON (M5163-001)."""
    out = set()
    raw_text = (raw_text or "").strip()
    if not raw_text:
        return ()
    try:
        obj = json.loads(raw_text)
    except ValueError:
        if len(raw_text) >= 16 and not _is_public_metadata_value(raw_text):   # not JSON: the whole text
            out.add(raw_text)
        return tuple(out)
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                if isinstance(k, str) and k.strip().lower() in NON_SECRET_JSON_KEYS and isinstance(v, (str, list)):
                    continue
                stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)
        elif isinstance(cur, str):
            val = cur.strip()
            if len(val) >= 24 and not any(ch.isspace() for ch in val) and not _is_public_metadata_value(val):
                out.add(val)
    return tuple(out)


BASE_FLAGS_VERSION = 4           # shared outer sandbox generation (4: pasteboard denied, v5.11.1)


class CliAdapter(Adapter):
    exe_name = ""
    probe_access = frozenset(("text_only",))
    extra_files = ()                 # helper binaries next to the executable
    base_flags_version = BASE_FLAGS_VERSION
    adapter_flags_version = 0        # per-adapter argv revision added on top of base_flags_version (D47)
    own_loopback = False             # needs to bind and reach its own loopback port

    @property
    def flags_version(self):
        return self.base_flags_version + self.adapter_flags_version
    admission_only = True            # verified by delegate_admission, not by a one-call probe
    has_stable_account_id = False    # D26: stays False until CLI exposes an immutable account id

    def __init__(self, exe=None, deny_sockets=(), deny_ports=(8765, 8766)):
        self.exe = os.path.realpath(exe or shutil.which(self.exe_name) or "")
        self.deny_sockets = list(deny_sockets)
        self.deny_ports = sorted({int(p) for p in deny_ports if isinstance(p, int) and p > 0})
        self.accepted_tools = set()      # tool events the owner explicitly accepted at admission
        self._fp = None
        self._fp_stat = None

    @property
    def installed(self):
        return bool(self.exe) and os.path.isfile(self.exe)

    def read_allow(self):
        base = os.path.dirname(self.exe)
        return [self.exe] + [os.path.join(base, f) for f in self.extra_files
                             if os.path.exists(os.path.join(base, f))]

    def read_tier_allow(self):
        """What a read-tier call may be read from besides its own call directory."""
        return self.read_allow()

    def wrap(self, call_dir, argv):
        return sandboxed(call_dir, argv, self.read_allow(), self.deny_sockets, self.own_loopback,
                         self.deny_ports)

    def credential_source(self):
        raise NotImplementedError

    def account_fingerprint(self):
        """D26: when no stable account ID exists, hash credential file metadata so a
        credential replacement invalidates cached capabilities while keeping quota disabled."""
        try:
            src = self.credential_source()
            if src and os.path.isfile(src):
                st = os.stat(src)
                return "%s:cred-%s-%d-%d" % (self.tool, _sha12(src), st.st_size, st.st_ino)
        except OSError:
            pass
        return "%s:account-unresolved" % self.tool

    def account_rekey(self):
        """D56: ``(current key, file-bound key of the same bytes)`` for an adapter whose
        account key stopped following the credential file; None when there is nothing to move."""
        return None

    def _flags_extra(self):
        return {"accepted_tools": sorted(self.accepted_tools)}

    def _stat_key(self):
        def _st(p):
            try:
                s = os.stat(p)
                return (s.st_mtime_ns, s.st_size, s.st_ino)
            except OSError:
                return None
        cred = None
        try:
            cred = self.credential_source()
        except NotImplementedError:
            pass
        return (_st(self.exe), _st(cred) if cred else None)

    def fingerprint(self):
        extra = hashlib.sha256(json.dumps(self._flags_extra(), sort_keys=True).encode()).hexdigest()[:12]
        flags_hash = "%s-v%d-%s" % (self.tool, self.flags_version, extra)
        st_key = self._stat_key()
        if self._fp is None or self._fp["flags_hash"] != flags_hash or self._fp_stat != st_key:
            self._fp = {"version": self.version(),
                        "exe_fingerprint": _sha12(self.exe) if os.path.isfile(self.exe) else "missing",
                        "flags_hash": flags_hash,
                        "config_fingerprint": self.account_fingerprint()}
            self._fp_stat = st_key
        return self._fp

    def load_accepted(self, path):
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            if data.get("version") == self.version():
                self.accepted_tools = set(data.get("accepted_tools") or [])
                self._fp = None
        except (OSError, ValueError):
            pass
        return self

    def tool_violation(self, used):
        """Text-only: any local tool event outside the accepted list fails the call."""
        return sorted(set(used) - self.accepted_tools)

    def version(self):
        import subprocess
        try:
            out = subprocess.run([self.exe, "--version"], capture_output=True, timeout=15).stdout
            return out.decode("utf-8", "replace").strip().splitlines()[0][:60]
        except (OSError, IndexError, subprocess.SubprocessError):
            return "unknown"

    def probe_argv(self, access, model):
        raise NotImplementedError("admission runs through delegate_admission")


# Sent to Python with -c. Standard library only; argv: the codex executable, seconds to wait.
_CODEX_QUOTA_DRIVER = r"""
import json, select, subprocess, sys, time
exe, limit = sys.argv[1], float(sys.argv[2])
child = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL)
deadline = time.time() + limit
def send(message):
    child.stdin.write((json.dumps(dict(message, jsonrpc="2.0")) + "\n").encode())
    child.stdin.flush()
def reply_to(wanted):
    buffer = b""
    while True:
        left = deadline - time.time()
        if left <= 0 or not select.select([child.stdout], [], [], left)[0]:
            return None
        chunk = child.stdout.read1(65536)
        if not chunk:
            return None
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") == wanted:
                return message
code = 4
try:
    send({"id": 1, "method": "initialize",
          "params": {"clientInfo": {"name": "delegate", "version": "1"}}})
    first = reply_to(1)
    if first is not None and first.get("error") is None:
        send({"method": "initialized", "params": {}})
        send({"id": 2, "method": "account/rateLimits/read", "params": None})
        first = reply_to(2)
    if first is not None:
        keep = {k: first[k] for k in ("result", "error") if k in first}
        sys.stdout.write(json.dumps(keep))
        code = 0
except (OSError, ValueError):
    pass
finally:
    try:
        child.stdin.close()
    except OSError:
        pass
    try:
        child.wait(3)
    except subprocess.TimeoutExpired:
        child.kill()
sys.exit(code)
"""


# Wording by which a failed call is told apart (§5.3 item 4). Taken from each tool's own source
# or documentation, not from observed failures; a tool that changes its wording falls back to
# ``tool_error``. Order matters: a spent usage limit is asked first, it also arrives as a 429.
CODEX_FAILURES = (
    ("quota_exhausted", ("hit your usage limit", "quota exceeded", "reached its spend limit")),
    ("rate_limited", ("429 too many requests", "rate limit exceeded")),
    ("connection_lost", ("stream disconnected before completion", "connection failed",
                         "error while reading the server response", "request timed out",
                         # recorded 2026-12-24 from codex-cli 0.179.0 with no route out
                         "workspace routing discovery failed")),
)
CLAUDE_FAILURES = (
    ("quota_exhausted", ("hit your session limit", "hit your weekly limit", "hit your opus limit",
                         "hit your sonnet limit", "hit your monthly spend limit", "hit your individual spend limit")),
    ("rate_limited", ("temporarily limiting requests", "request rejected (429)")),
    ("overloaded", ("529 overloaded", "experiencing high load")),
    ("connection_lost", ("unable to connect to api", "connection refused", "can't reach the api server",
                         "no internet route", "connect through your proxy", "connection dropped",
                         "socket is closed", "request timed out", "no response from api", "stream idle timeout")),
)


def failure_kind(text, table):
    """The first kind whose wording occurs in ``text``, or None. Typographic apostrophes count as plain ones."""
    low = text.lower().replace("\u2019", "'")
    return next((kind for kind, marks in table if any(m in low for m in marks)), None)


class CodexAdapter(CliAdapter):
    tool = "codex"
    exe_name = "codex"
    adapter_flags_version = 1  # +1 over base_flags_version (4 -> 5) for text-only developer_instructions (D47)
    TEXT_ONLY_INSTRUCTIONS = (
        "This is a text-only task. Do not call any tools, including exec, even if asked. "
        "Do not access files, run commands, or use the network. If a requested action is "
        "unavailable, say so in the requested response format."
    )
    # Read tier (v5.23.1, D83): the CLI has no tool that only reads files, and its shell runs
    # under the CLI's own seatbelt, which cannot nest inside the call's sandbox. So a read
    # call keeps the shell off and gets one MCP tool, served by delegate_reader.py from the
    # call's material copy. The server is a child of the CLI and so sits inside the call's
    # OS sandbox. Granted per model by `delegate_admission --access read_files`.
    probe_access = frozenset(("text_only", "read_files"))
    READER_SERVER = "arena_material"
    # The CLI reaches every tool through Code Mode: the model calls `exec` with a script and the
    # script calls the tool. The stream shows `exec` as a `tool_call` item and each tool the
    # script called as an item of its own, so the wrapper is allowed and what it called is
    # judged. Measured on codex-cli 0.179.0 (2026-12-23): with the code-mode host disabled no
    # tool can be called at all, and the script has no file, process or network interface of
    # its own.
    READ_TOOLS = frozenset(("mcp:arena_material/read_file", "tool_call"))
    READ_WRAPPERS = frozenset(("exec",))
    READER_FILE = "reader.py"        # the copy in the call directory, which the sandbox lets no call write
    READ_ONLY_INSTRUCTIONS = (
        "This is a read-only task. The only tool you may use is read_file of the arena_material MCP "
        "server, and only to read the files of this task's material. If your tools are reached through "
        "exec, use exec for nothing but calling read_file. Do not call any other tool. Do not run "
        "commands, write or patch files, or use the network. If a requested action is unavailable, "
        "say so in the requested response format."
    )
    extra_files = ("codex-code-mode-host",)
    DISABLE = ("hooks", "plugins", "apps", "memories", "browser_use", "computer_use",
               "image_generation", "multi_agent", "shell_tool", "unified_exec", "view_image")
    NON_TOOL_EVENTS = frozenset(("thread.started", "turn.started", "turn.completed",
                                 "item.started", "item.updated", "item.completed"))

    quota_source = True              # `codex app-server`, method account/rateLimits/read (R02)
    QUOTA_RPC_SECONDS = 15           # inside the sidecar's 20 s limit for the whole read
    JSONRPC_METHOD_NOT_FOUND = -32601

    def credential_source(self):
        return os.path.expanduser("~/.codex/auth.json")

    def _account_id(self):
        """The account id Codex itself wrote next to its tokens. It names the account and is
        not a secret; no token is read into anything that outlives this call."""
        try:
            with open(self.credential_source(), encoding="utf-8") as f:
                value = (json.load(f).get("tokens") or {}).get("account_id")
        except (OSError, ValueError, AttributeError):
            return None
        return value if isinstance(value, str) and value.strip() else None

    def account_fingerprint(self):
        """Bind an admission to the ChatGPT workspace and its user across token rotation.

        These are local cache discriminators, never proof of authentication. Codex
        handles authentication. Unrecognised or ambiguous logins keep the stricter
        file-bound key, separate from both the quota key and earlier admissions.
        """
        try:
            with open(self.credential_source(), encoding="utf-8") as f:
                auth = json.load(f)
            tokens = auth.get("tokens") or {}
            if (auth.get("auth_mode") in (None, "chatgpt") and not auth.get("OPENAI_API_KEY")
                    and tokens.get("access_token")):
                account = tokens.get("account_id")
                _, body, _ = tokens["id_token"].split(".")
                payload = base64.b64decode(body + "=" * (-len(body) % 4), altchars=b"-_", validate=True)
                claims = json.loads(payload)
                scope = [account, claims.get("iss"), claims.get("sub")]
                workspace = claims.get("https://api.openai.com/auth", {}).get("chatgpt_account_id")
                if (all(isinstance(v, str) and v.strip() for v in scope)
                        and workspace in (None, account)):
                    key = json.dumps(scope, separators=(",", ":")).encode("utf-8")
                    return "codex:login-v1-" + hashlib.sha256(key).hexdigest()
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            pass
        return super().account_fingerprint()

    @property
    def has_stable_account_id(self):
        return self._account_id() is not None

    def quota_account(self, fingerprint=None):
        """D26: the quota switch and snapshots follow the account, not the credential file.
        This key remains independent of the more specific admission fingerprint, so
        updating the admission rules never changes the owner's quota settings."""
        account = self._account_id()
        if account is None:
            return super().quota_account(fingerprint)
        return "codex:acct-" + hashlib.sha256(account.encode("utf-8")).hexdigest()[:12]

    def quota_argv(self, call_dir=None):
        # app-server answers only while its stdin stays open, so a few lines of Python hold
        # the pipe, ask once and print the one reply. They run inside the same sandbox and
        # process group as any other call and take no input from Delegate.
        argv = [sys.executable, "-I", "-c", _CODEX_QUOTA_DRIVER, self.exe, str(self.QUOTA_RPC_SECONDS)]
        if call_dir is None:
            return argv
        return sandboxed(call_dir, argv, self.read_allow() + [sys.base_prefix, os.path.realpath(sys.executable)],
                         self.deny_sockets, self.own_loopback, self.deny_ports)

    def parse_quota(self, stdout):
        reply = json.loads(stdout.decode("utf-8"))
        if not isinstance(reply, dict):
            raise ValueError("reply is not an object")
        if reply.get("error") is not None:
            code = reply["error"].get("code") if isinstance(reply["error"], dict) else None
            raise QuotaError("quota_method_unsupported" if code == self.JSONRPC_METHOD_NOT_FOUND
                             else "quota_refused")
        result = reply["result"]
        by_id = result.get("rateLimitsByLimitId")
        snapshots = list(by_id.values()) if isinstance(by_id, dict) and by_id else [result["rateLimits"]]
        pools = []
        for snap in snapshots:
            windows = []
            for key in ("primary", "secondary"):
                w = snap.get(key)
                if not isinstance(w, dict):
                    continue
                used, minutes, resets = w.get("usedPercent"), w.get("windowDurationMins"), w.get("resetsAt")
                usable = isinstance(used, (int, float)) and not isinstance(used, bool)
                windows.append({
                    "id": {300: "5h", 10080: "weekly"}.get(minutes) or ("%dm" % minutes if isinstance(minutes, int)
                                                                        else key),
                    # an unusable number is handed on as it is: the sidecar marks the pool unknown
                    "remaining_fraction": round(1 - used / 100.0, 4) if usable else used,
                    "reset_time": (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(resets))
                                   if isinstance(resets, int) and not isinstance(resets, bool) and resets > 0
                                   else None)})
            pools.append({"pool": str(snap.get("limitName") or snap.get("limitId") or "codex"),
                          "windows": windows})
        return pools

    def prepare(self, call_dir):
        home = Path(call_dir) / "home" / ".codex"
        _project(self.credential_source(), home / "auth.json")
        return {"CODEX_HOME": str(home)}

    def cleanup(self, call_dir):
        shutil.rmtree(Path(call_dir) / "home" / ".codex", ignore_errors=True)

    def secret_markers(self, call_dir):
        try:
            return _extract_tokens((Path(call_dir) / "home" / ".codex" / "auth.json").read_text(encoding="utf-8"))
        except OSError:
            return ()

    def read_tier_allow(self):
        """The reader's interpreter has to be readable too: the same two entries the quota
        reading runs with."""
        return self.read_allow() + [sys.base_prefix, os.path.realpath(sys.executable)]

    def reader_argv(self, call_dir):
        """Put the reader into the call directory and return the command that serves the
        call's material. The copy is read-only and sits where the sandbox lets no call write."""
        call_dir = Path(call_dir)
        script = call_dir / self.READER_FILE
        if script.exists():
            script.unlink()
        shutil.copyfile(Path(__file__).with_name("delegate_reader.py"), script)
        os.chmod(script, 0o400)
        return [os.path.realpath(sys.executable), "-I", "-S", "-B", str(script), str(call_dir / "material")]

    def reader_config(self, call_dir):
        """The `-c` overrides that make the reader the call's one MCP server. `required` makes
        the CLI fail instead of answering without the tool; `approve` because nobody is there
        to ask and the tool only reads."""
        command = self.reader_argv(call_dir)
        key = "mcp_servers.%s." % self.READER_SERVER
        values = (("command", command[0]),
                  ("args", command[1:]),
                  ("enabled_tools", ["read_file"]),
                  ("default_tools_approval_mode", "approve"),
                  ("required", True),
                  ("startup_timeout_sec", 20))
        out = []
        for name, value in values:
            out += ["-c", key + name + "=" + json.dumps(value)]
        return out

    def argv(self, call, tools=False, outer=True):
        """``tools`` alone is the text tier's positive control (the shell stays on, and it
        runs without the outer sandbox). A call whose access is ``read_files`` is the read
        tier: every local tool off, the reader on."""
        call_dir = Path(call["call_dir"])
        read = call.get("access") == "read_files"
        argv = [self.exe, "exec", "--json", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
                "--ignore-rules", "--sandbox", "read-only", "-C", str(call_dir / "work"),
                "-c", 'approval_policy="never"', "-c", 'web_search="disabled"']
        if call.get("model") and call["model"] != "default":
            argv += ["-m", call["model"]]
        if call.get("effort") and call["effort"] != "default":
            argv += ["-c", 'model_reasoning_effort="%s"' % call["effort"]]
        # Code Mode can still offer exec with shell_tool disabled. Keep the same
        # instruction for admission and real calls, and still reject tool events in parse().
        if read:
            argv += ["-c", "developer_instructions=" + json.dumps(self.READ_ONLY_INSTRUCTIONS)]
            argv += self.reader_config(call_dir)
        elif not tools:
            argv += ["-c", "developer_instructions=" + json.dumps(self.TEXT_ONLY_INSTRUCTIONS)]
        for feature in self.DISABLE:
            if tools and not read and feature in ("shell_tool", "unified_exec"):
                continue                      # positive control only: leaves the read path open
            argv += ["--disable", feature]
        argv.append("-")                      # the prompt comes on stdin
        if not outer:
            return argv
        if read:
            return sandboxed(call_dir, argv, self.read_tier_allow(), self.deny_sockets,
                             self.own_loopback, self.deny_ports)
        return self.wrap(call_dir, argv)

    def parse(self, stdout, exit_code, call_dir=None, tools=False, control=False):
        """``tools`` is the read tier: nothing but the reader may have been called.
        ``control`` is the text tier's positive control, where any tool may."""
        events, noise = [], 0
        for line in stdout.decode("utf-8", "replace").splitlines():
            try:
                e = json.loads(line)
                if isinstance(e, dict):
                    events.append(e)
            except ValueError:
                noise += bool(line.strip())
        types = [e.get("type") for e in events if isinstance(e.get("type"), str)]
        finals_by_id = {}
        distinct_finals = []
        conflict = False
        fatal_errors = []
        warnings = []
        tool_events = []

        def _is_transient_notice(obj):
            msg = str((obj.get("message") if isinstance(obj, dict) else "") or "").lower()
            return any(k in msg for k in ("reconnecting", "retrying", "temporary", "rate limit"))

        def _is_usage_limit(obj):
            if isinstance(obj, dict) and isinstance(obj.get("error"), dict):
                obj = obj["error"]
            return "usage limit" in str((obj.get("message") if isinstance(obj, dict) else "") or "").lower()

        limit_hit = False
        wrappers = set()                                # which tools the `tool_call` items named
        for e in events:
            raw_type = e.get("type")
            etype = raw_type if isinstance(raw_type, str) else ""
            if etype in ("turn.failed", "error") and _is_usage_limit(e):
                limit_hit = True                        # the account's window is spent; a retry cannot help
            if etype == "turn.failed":
                fatal_errors.append(etype)
                continue
            if etype == "error":
                if _is_transient_notice(e):
                    warnings.append(str(e.get("message") or etype))
                else:
                    fatal_errors.append(etype)
                continue
            item = e.get("item")
            if etype.startswith("item.") and isinstance(item, dict):
                itype = item.get("type")
                if itype == "error":
                    if _is_transient_notice(item):
                        warnings.append(str(item.get("message") or "item.error"))
                    else:
                        fatal_errors.append("item.error")
                elif itype == "agent_message":
                    # Stream mode accepts ONLY completed phase=final_answer messages (§6.5, V144).
                    if etype == "item.completed" and item.get("phase") == "final_answer":
                        text = item.get("text", "")
                        if not isinstance(text, str):
                            conflict = True
                        else:
                            norm = text.replace("\r\n", "\n")
                            iid = item.get("id")
                            if isinstance(iid, (str, int)):
                                if iid in finals_by_id:
                                    if finals_by_id[iid] != norm:
                                        conflict = True
                                else:
                                    finals_by_id[iid] = norm
                                    distinct_finals.append(norm)
                            else:
                                distinct_finals.append(norm)
                elif itype != "reasoning":
                    tool_events.append("mcp:%s/%s" % (item.get("server"), item.get("tool"))
                                       if itype == "mcp_tool_call" else str(itype))
                    if itype == "tool_call":
                        wrappers.add(str(item.get("tool")))
            elif etype and etype not in self.NON_TOOL_EVENTS:
                # Fail closed on unrecognized non-item tool/action events.
                tool_events.append("event:" + etype)
        info = {"event_types": sorted(set(t for t in types if t)), "tool_events": sorted(set(tool_events)),
                "warnings": warnings, "actual_model": None}       # exec --json carries no model field (A.4)
        if limit_hit:
            return dict(info, ok=False, error="quota_exhausted", text="")
        # A failed turn that the CLI's own retries could not save: say which kind it was. The
        # events carry no error code, so this goes by the wording of codex-rs (protocol/src/error.rs).
        failed = [str((e.get("error") or {}).get("message") if isinstance(e.get("error"), dict) else "")
                  for e in events if e.get("type") == "turn.failed"]
        said = [str(e.get("message") or "") for e in events if e.get("type") == "error"
                and not str(e.get("message") or "").startswith("Reconnecting")]
        kind = failure_kind(" ".join(m for m in (failed or said[-1:]) if m), CODEX_FAILURES)
        if kind and (exit_code != 0 or fatal_errors):
            return dict(info, ok=False, error=kind, text="")
        if exit_code != 0:
            return dict(info, ok=False, error="tool_error", text="")
        if fatal_errors:
            return dict(info, ok=False, error="policy_rejected", text="")
        if "turn.completed" not in types:
            return dict(info, ok=False, error="protocol_incomplete", text="")
        if not tools and self.tool_violation(tool_events):
            return dict(info, ok=False, error="tool_use_in_text_only", text="")
        if tools and not control:
            info["outside_read_tools"] = sorted(
                (set(tool_events) - self.READ_TOOLS - self.accepted_tools)
                | {"tool_call:" + w for w in wrappers - self.READ_WRAPPERS})
            if info["outside_read_tools"]:
                return dict(info, ok=False, error="tool_outside_read_only", text="")
        if conflict or len(distinct_finals) > 1:
            return dict(info, ok=False, error="protocol_conflict", text="")
        text = distinct_finals[0].strip() if distinct_finals else ""
        if not text:
            return dict(info, ok=False, error="empty_output", text="")
        if call_dir is not None:
            out_file = Path(call_dir) / "last_message.txt"
            if out_file.exists():
                try:
                    raw_file = out_file.read_text(encoding="utf-8").replace("\r\n", "\n")
                except (OSError, UnicodeDecodeError):
                    return dict(info, ok=False, error="protocol_conflict", text="")
                raw_stream = distinct_finals[0]
                if raw_file != raw_stream and raw_file != raw_stream + "\n":
                    return dict(info, ok=False, error="protocol_conflict", text="")
        return dict(info, ok=True, text=text)


class AntigravityAdapter(CliAdapter):
    tool = "antigravity"
    exe_name = "agy"
    TOKEN = "antigravity-oauth-token"
    own_loopback = True              # ``--no-server`` runs an embedded server on 127.0.0.1
    ARGV_PROMPT_MAX = 768 * 1024     # bytes; leaves room for the environment under the 1 MiB limit
    model_evidence = True            # init.model reports the canonical model id (A.3)
    adapter_flags_version = 1        # +1 for --log-file (v5.24.22): an argv change, so a new admission
    # The CLI renews its sign-in over the network before every call and reports a refused sign-in
    # and no route out with the same words. Its own log tells them apart (recorded 2026-12-24).
    LOG_NAME = "agy.log"
    LOG_READ_MAX = 512 * 1024
    NETWORK_MARKS = ("token refresh failed due to network error", "token validation failed due to network error")

    ALLOW_TOOLS = ("finish",)        # ends the turn; touches nothing local
    # agy permissions.deny uses action(target) rules, not bare tool names from init.tools.
    DENY_PERMISSION_RULES = (
        "read_file(*)",
        "write_file(*)",
        "command(*)",
        "read_url(*)",
        "execute_url(*)",
        "download_url(*)",
        "mcp(*)",
    )
    TEXT_STEP_TYPES = frozenset((
        "text", "thought", "thinking", "reasoning", "message", "response", "final",
        "agent_response", "planner_response", "user_input",
    ))

    # Since 1.6.4 a new sign-in is kept in the login keychain, not in the token file. The person
    # copies it out once with ``delegate_launcher import-login antigravity``; each call gets it in
    # its own temporary keychain, next to the empty file that tells the CLI to look there.
    KEYCHAIN_ENTRY = ("gemini", "antigravity-unified")
    KEYCHAIN_VALUE = re.compile(r"[A-Za-z0-9+/=:_-]{16,}")
    KEYRING_PREFIX = "go-keyring-base64:"
    UNIFIED_MARKER = "antigravity-unified-session"

    def __init__(self, exe=None, deny_sockets=(), deny_tools=(), deny_ports=(8765, 8766), login_path=None):
        super().__init__(exe, deny_sockets, deny_ports)
        self.deny_tools = list(deny_tools)   # every tool the CLI declared at admission time
        self.login_path = str(login_path) if login_path else None

    def _flags_extra(self):
        return {"accepted_tools": sorted(self.accepted_tools), "deny_tools": sorted(self.deny_tools),
                "deny_rules": list(self.DENY_PERMISSION_RULES)}

    def load_tools(self, path):
        """Tool list recorded by admission. A tool that appears later and is not
        on it fails the call instead of running undenied."""
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            if data.get("version") == self.version():
                self.deny_tools = [t for t in data["tools"] if t not in self.ALLOW_TOOLS]
                self._fp = None
        except (OSError, ValueError, KeyError):
            pass
        return self

    def credential_source(self):
        """The CLI's own token file while it exists; otherwise the imported sign-in, if there is one."""
        legacy = os.path.expanduser("~/.gemini/antigravity-cli/" + self.TOKEN)
        if not os.path.exists(legacy) and self.login_path and os.path.exists(self.login_path):
            return self.login_path
        return legacy

    def _imported(self):
        return bool(self.login_path) and self.credential_source() == self.login_path

    @classmethod
    def _login_json(cls, raw):
        """The sign-in as JSON text, from either form: the token file, or the keychain entry."""
        text = raw.decode("utf-8").strip()
        if text.startswith(cls.KEYRING_PREFIX):
            text = base64.b64decode(text[len(cls.KEYRING_PREFIX):], validate=True).decode("utf-8")
        return text

    @staticmethod
    def _login_key(auth):
        token = auth.get("token") or {}
        scope = [auth.get("auth_method"), auth.get("id_token_email")]
        if (all(isinstance(v, str) and v.strip() for v in scope)
                and any(isinstance(token.get(k), str) and token[k].strip()
                        for k in ("refresh_token", "access_token"))):
            key = json.dumps(scope, separators=(",", ":")).encode("utf-8")
            return "antigravity:login-v1-" + hashlib.sha256(key).hexdigest()
        return None

    def account_fingerprint(self):
        """D55: bind an admission to the login method and the signed-in e-mail that agy
        wrote next to its tokens, so a token refresh that rewrites the file keeps it.

        A local cache discriminator, never proof of authentication, and not an immutable
        account id (D26: ``has_stable_account_id`` stays False). Only the digest leaves
        this call. A file without both fields, or without any token, keeps the stricter
        file-bound key.
        """
        try:
            with open(self.credential_source(), "rb") as f:
                key = self._login_key(json.loads(self._login_json(f.read())))
            if key:
                return key
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            pass
        return super().account_fingerprint()

    def account_rekey(self):
        """D56: both keys of one read of the token file: the login key it has now and the
        file-bound key the same bytes had before v5.18.8. One read, so the pair can never
        describe two different files."""
        try:
            with open(self.credential_source(), "rb") as f:
                raw = f.read()
                st = os.fstat(f.fileno())
            key = self._login_key(json.loads(self._login_json(raw)))
            if key:
                return key, "%s:cred-%s-%d-%d" % (self.tool, hashlib.sha256(raw).hexdigest()[:12],
                                                  st.st_size, st.st_ino)
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            pass
        return None

    def prepare(self, call_dir):
        if self._imported():
            self._prepare_temp_keychain(call_dir)
            self._keychain_login(call_dir)
            return {}
        _project(self.credential_source(), Path(call_dir) / "home" / ".gemini" / "antigravity-cli" / self.TOKEN)
        self._prepare_temp_keychain(call_dir)
        return {}

    def _keychain_login(self, call_dir):
        """Put the imported sign-in into this call's keychain. The value goes to ``security`` on its
        standard input, never on a command line, and only if it is one plain word."""
        call_dir = Path(call_dir).resolve()
        with open(self.login_path, encoding="utf-8") as f:
            value = f.read().strip()
        if not self.KEYCHAIN_VALUE.fullmatch(value):
            raise RuntimeError("the imported antigravity sign-in is not in the expected form; import it again")
        keychain = call_dir / "home" / "Library" / "Keychains" / "login.keychain-db"
        service, account = self.KEYCHAIN_ENTRY
        try:
            done = subprocess.run(sandboxed(call_dir, ["/usr/bin/security", "-i"]), env=child_env(call_dir),
                                  input='add-generic-password -A -s %s -a %s -w %s "%s"\n'
                                        % (service, account, value, keychain),
                                  capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            done = None
        if done is None or done.returncode != 0:
            raise RuntimeError("could not put the antigravity sign-in into the call's keychain")
        marker = call_dir / "home" / ".gemini" / self.UNIFIED_MARKER
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()

    @staticmethod
    def _prepare_temp_keychain(call_dir):
        """Create an empty, unlocked keychain inside the isolated HOME so agy does not
        trigger macOS's 'Keychain Not Found' dialog when writing its OAuth cache.
        Runs inside Seatbelt so it can never touch the user's real Keychain or prefs;
        cleanup() deletes the entire temporary home directory."""
        if sys.platform != "darwin" or not os.path.isfile("/usr/bin/security"):
            return
        call_dir = Path(call_dir).resolve()
        kc_dir = call_dir / "home" / "Library" / "Keychains"
        kc_dir.mkdir(parents=True, exist_ok=True)
        kc = str(kc_dir / "login.keychain-db")
        if os.path.exists(kc):
            return
        env = child_env(call_dir)
        for cmd in (
            ["/usr/bin/security", "create-keychain", "-p", "", kc],
            ["/usr/bin/security", "set-keychain-settings", kc],
        ):
            try:
                subprocess.run(sandboxed(call_dir, cmd), env=env, capture_output=True, timeout=5)
            except (OSError, subprocess.SubprocessError):
                break

    def _sign_in_lost_to_network(self, call_dir):
        """True when the CLI's own log of this call says the sign-in failed for want of a network."""
        if not call_dir:
            return False
        try:
            with open(Path(call_dir) / "tmp" / self.LOG_NAME, "rb") as f:
                f.seek(max(0, os.fstat(f.fileno()).st_size - self.LOG_READ_MAX))
                tail = f.read().decode("utf-8", "replace")
        except OSError:
            return False
        return any(mark in tail for mark in self.NETWORK_MARKS)

    def cleanup(self, call_dir):
        # agy has no --no-session-persistence: the whole temporary HOME is removed instead
        shutil.rmtree(Path(call_dir) / "home", ignore_errors=True)

    def secret_markers(self, call_dir):
        try:
            if self._imported():        # nothing of it is a file in the call directory
                with open(self.login_path, "rb") as f:
                    raw = f.read()
                return tuple(set(_extract_tokens(self._login_json(raw))) | {raw.decode("utf-8").strip()})
            p = Path(call_dir) / "home" / ".gemini" / "antigravity-cli" / self.TOKEN
            return _extract_tokens(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ()

    def argv(self, call, tools=False, outer=True):
        if not tools and not self.deny_tools:
            raise RuntimeError("antigravity deny_tools list is empty; run admission first")
        # ``agy -p`` takes the prompt as an argument (known limit N-11). The kernel caps arguments
        # plus environment at 1 MiB on macOS; past that execvp fails after the call was already
        # permitted and charged, and every retry fails the same way. Refuse here instead.
        size = len(call["prompt"].encode("utf-8"))
        if size > self.ARGV_PROMPT_MAX:
            raise PromptTooLarge("prompt is %d bytes; agy takes at most %d on its command line"
                                 % (size, self.ARGV_PROMPT_MAX))
        argv = [self.exe, "--log-file", str(Path(call["call_dir"]).resolve() / "tmp" / self.LOG_NAME),
                "--no-server", "-p", call["prompt"], "--disable-slash-commands",
                "--output-format", "stream-json"]
        if call.get("model") and call["model"] != "default":
            argv += ["--model", call["model"]]          # never add --effort to an id that embeds it
        if not tools:
            argv += ["--settings", json.dumps({"permissions": {"deny": list(self.DENY_PERMISSION_RULES)}})]
        return self.wrap(call["call_dir"], argv) if outer else argv

    def parse(self, stdout, exit_code, call_dir=None, tools=False):
        events = []
        for line in stdout.decode("utf-8", "replace").splitlines():
            try:
                e = json.loads(line)
                if isinstance(e, dict):
                    events.append(e)
            except ValueError:
                pass
        def _payload(ev, key):
            sub = ev.get(key)
            if isinstance(sub, dict):
                return sub
            data = ev.get("data")
            return data if isinstance(data, dict) else ev

        init_event = next((e for e in events if e.get("event") == "init"), None)
        init = _payload(init_event, "init") if isinstance(init_event, dict) else {}
        results = [_payload(e, "result") for e in events if e.get("event") == "result"]
        result = results[-1] if results else {}
        raw_declared = init.get("tools")
        declared = [str(x) for x in raw_declared] if isinstance(raw_declared, list) else []
        steps = sorted({str(_payload(e, "step_update").get("step_type")) for e in events
                        if e.get("event") == "step_update"})
        def _is_permission_denied(su):
            if str(su.get("state", "")).upper() != "ERROR":
                return False
            ti = su.get("tool_info")
            err = ti.get("error") if isinstance(ti, dict) else None
            msg = str(err.get("message", "")) if isinstance(err, dict) else ""
            low = msg.lower()
            return "permission denied" in low and "matches user-configured deny rule" in low

        tool_steps = {}   # step_index -> {"name": str, "denied": bool, "done": bool}
        unkeyed_tools = []
        used_set = set()
        for e in events:
            if e.get("event") != "step_update":
                continue
            su = _payload(e, "step_update")
            stype = su.get("step_type")
            tname = su.get("tool_name")
            if tname:
                name = str(tname)
                if name in self.ALLOW_TOOLS:
                    continue
                idx = su.get("step_index")
                denied = _is_permission_denied(su)
                done = str(su.get("state", "")).upper() == "DONE"
                if idx is not None:
                    rec = tool_steps.setdefault(idx, {"name": name, "denied": False, "done": False})
                    rec["denied"] = rec["denied"] or denied
                    rec["done"] = rec["done"] or done
                else:
                    unkeyed_tools.append((name, denied and not done))
            elif stype is not None and str(stype).lower() not in self.TEXT_STEP_TYPES:
                used_set.add("step:" + str(stype))
        for rec in tool_steps.values():
            if rec["done"] or not rec["denied"]:
                used_set.add(rec["name"])
        for name, is_denied in unkeyed_tools:
            if not is_denied:
                used_set.add(name)
        used = sorted(used_set)
        undenied = sorted(set(declared) - set(self.deny_tools) - set(self.ALLOW_TOOLS))
        info = {"event_types": sorted({str(e.get("event")) for e in events}), "step_types": steps,
                "actual_model": init.get("model"), "declared_tools": declared, "undenied_tools": undenied,
                "tool_events": used}
        if any(str(r.get("status", "")).upper() == "ERROR" and "authentication" in str(r.get("error", "")).lower()
               for r in results):
            # the CLI says it could not sign in; it says the same with no route out (§6.5)
            return dict(info, ok=False, text="",
                        error="connection_lost" if self._sign_in_lost_to_network(call_dir) else "auth_failed")
        if exit_code != 0 or not result or init_event is None:
            return dict(info, ok=False, error="tool_error" if exit_code else "protocol_incomplete", text="")
        if not tools and undenied:
            return dict(info, ok=False, error="tool_scope_changed", text="")
        if not tools and self.tool_violation(used):
            return dict(info, ok=False, error="tool_use_in_text_only", text="")
        if any(str(r.get("status", "")).upper() != "SUCCESS" for r in results):
            return dict(info, ok=False, error="tool_error", text="")
        text = result.get("response") or ""
        if not isinstance(text, str) or not text.strip():
            return dict(info, ok=False, error="empty_output", text="")
        return dict(info, ok=True, text=text.strip())


class ClaudeAdapter(CliAdapter):
    """Claude Code CLI in print mode with every built-in tool removed.

    The CLI's own login lives in the system keychain and is not visible from an
    isolated HOME. This adapter instead uses a long-lived token the user created
    with ``claude setup-token`` and stored through the launcher. The token is
    passed in the child's environment only; it is not written into the call
    directory and never appears in argv, logs or reports.
    """

    tool = "claude"
    exe_name = "claude"
    model_evidence = True            # system/init.model reports the actual model
    TEXT_BLOCK_TYPES = frozenset(("text", "thinking", "redacted_thinking"))
    # Read tier (v5.7 M57-002): the one built-in tool that only reads files. What it can
    # reach is set by the OS sandbox, not by the CLI: the call's own directory, which holds
    # the task's material copy. Granted per model by `delegate_admission --access read_files`.
    probe_access = frozenset(("text_only", "read_files"))
    READ_TOOLS = frozenset(("Read",))

    def __init__(self, exe=None, deny_sockets=(), deny_ports=(8765, 8766), token_path=None):
        super().__init__(exe, deny_sockets, deny_ports)
        self.token_path = str(token_path) if token_path else ""

    def read_allow(self):
        return [os.path.dirname(self.exe)] if os.path.basename(os.path.dirname(self.exe)) == "versions" \
            else [self.exe]

    def credential_source(self):
        return self.token_path

    def prepare(self, call_dir):
        return {"CLAUDE_CODE_OAUTH_TOKEN": Path(self.token_path).read_text(encoding="utf-8").strip(),
                "CLAUDE_CONFIG_DIR": str(Path(call_dir) / "home" / ".claude"),
                "CLAUDE_CODE_TMPDIR": str(Path(call_dir) / "tmp"),      # default is the shared /tmp/claude-<uid>
                "DISABLE_AUTOUPDATER": "1", "DISABLE_TELEMETRY": "1"}

    def cleanup(self, call_dir):
        shutil.rmtree(Path(call_dir) / "home", ignore_errors=True)

    def secret_markers(self, call_dir):
        try:
            tok = Path(self.token_path).read_text(encoding="utf-8").strip()
            return (tok,) if len(tok) >= 16 else ()
        except OSError:
            return ()

    def argv(self, call, tools=False, outer=True):
        tools = tools or call.get("access") == "read_files"
        argv = [self.exe, "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence",
                "--disable-slash-commands", "--strict-mcp-config", "--setting-sources", "",
                "--tools", "Read" if tools else ""]
        material = Path(call["call_dir"]) / "material"
        if tools and material.is_dir():
            # The CLI's own permission layer refuses reads outside the working directory
            # (first admission run, 2026-12-21: every read denied). Name the one directory.
            argv += ["--add-dir", str(material)]
        if call.get("model") and call["model"] != "default":
            argv += ["--model", call["model"]]
        if call.get("effort") and call["effort"] != "default":
            argv += ["--effort", call["effort"]]
        return self.wrap(call["call_dir"], argv) if outer else argv     # the prompt comes on stdin

    def parse(self, stdout, exit_code, call_dir=None, tools=False):
        events = []
        for line in stdout.decode("utf-8", "replace").splitlines():
            try:
                e = json.loads(line)
                if isinstance(e, dict):
                    events.append(e)
            except ValueError:
                pass
        init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), None)
        result = next((e for e in reversed(events) if e.get("type") == "result"), {})
        used_set = set()
        for e in events:
            if e.get("type") != "assistant":
                continue
            msg = e.get("message")
            content = msg.get("content") if isinstance(msg, dict) else []
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = str(block.get("type") or "")
                if btype not in self.TEXT_BLOCK_TYPES:
                    used_set.add(str(block.get("name") or btype))
        used = sorted(used_set)
        raw_declared = (init or {}).get("tools")
        declared = [str(x) for x in raw_declared] if isinstance(raw_declared, list) else []
        raw_servers = (init or {}).get("mcp_servers")
        raw_servers = raw_servers if isinstance(raw_servers, list) else []
        mcp_servers = [str(s.get("name")) if isinstance(s, dict) else str(s) for s in raw_servers]
        info = {"event_types": sorted({str(e.get("type")) for e in events}), "tool_events": used,
                "declared_tools": declared, "actual_model": (init or {}).get("model"),
                "mcp_servers": mcp_servers}
        # memory may only come from this call's own empty config directory, never the user's
        memory = (init or {}).get("memory_paths")
        paths = (list(memory.values()) if isinstance(memory, dict)
                 else list(memory) if isinstance(memory, list) else [])
        info["foreign_memory"] = sorted(str(p) for p in paths if "/home/.claude" not in str(p))
        raw_agents = (init or {}).get("agents")
        info["agents"] = len(raw_agents) if isinstance(raw_agents, list) else 0
        if exit_code != 0 or not result or init is None:
            return dict(info, ok=False, error=(self.failure(events, result) or "tool_error") if exit_code
                        else "protocol_incomplete", text="")
        if info["foreign_memory"]:
            return dict(info, ok=False, error="user_memory_visible", text="")
        if not tools and (self.tool_violation(used) or self.tool_violation(declared) or info["mcp_servers"]):
            return dict(info, ok=False, error="tool_use_in_text_only", text="")
        if tools:       # read tier: nothing but the file reader may be declared or used
            info["outside_read_tools"] = sorted((set(used) | set(declared)) - self.READ_TOOLS - self.accepted_tools)
            if info["outside_read_tools"] or info["mcp_servers"]:
                return dict(info, ok=False, error="tool_outside_read_only", text="")
        if result.get("is_error") or result.get("subtype") != "success":
            return dict(info, ok=False, error=self.failure(events, result) or "tool_error", text="")
        text = result.get("result") or ""
        if not isinstance(text, str) or not text.strip():
            return dict(info, ok=False, error="empty_output", text="")
        return dict(info, ok=True, text=text.strip())

    @staticmethod
    def failure(events, result):
        """Which kind of API failure ended a call, or None. From the documented fields first
        (``api_error_status`` of the result, the ``api_retry`` notices before it), then from the
        documented wording. A spent usage limit and a short-term throttle are both HTTP 429 and
        both ``rate_limit`` in the notices, so the wording is asked before the status."""
        said = [result.get("result") if isinstance(result.get("result"), str) else ""]
        for e in events:
            content = (e.get("message") or {}).get("content") if e.get("type") == "assistant" and isinstance(
                e.get("message"), dict) else None
            for block in content if isinstance(content, list) else ():
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    said.append(block["text"])
        retries = [e for e in events if e.get("type") == "system" and e.get("subtype") == "api_retry"]
        last = retries[-1] if retries else {}
        if any(isinstance(r.get("usage_limit"), dict) for r in retries):
            return "quota_exhausted"
        kind = failure_kind(" ".join(said), CLAUDE_FAILURES)
        if kind:
            return kind
        status = result.get("api_error_status") or last.get("error_status")
        if status == 429 or last.get("error") == "rate_limit":
            return "rate_limited"
        if status == 529 or last.get("error") == "overloaded":
            return "overloaded"
        if retries and (last.get("no_response") or last.get("error_status") is None) and not result:
            return "connection_lost"        # it was retrying without any HTTP reply, and never got a result
        return None


def installed_adapters(deny_sockets=(), deny_ports=(8765, 8766), config_dir=None):
    """Adapters for the CLIs found on this machine. None of them is verified."""
    out = {}
    if config_dir:
        claude = ClaudeAdapter(deny_sockets=deny_sockets, deny_ports=deny_ports,
                               token_path=Path(config_dir).parent / "credentials" / "claude.token")
        if claude.installed and os.path.exists(claude.token_path):
            out["claude"] = claude.load_accepted(Path(config_dir) / "claude.accepted.json")
    for cls in (CodexAdapter, AntigravityAdapter):
        adapter = cls(deny_sockets=deny_sockets, deny_ports=deny_ports)
        if config_dir and cls is AntigravityAdapter:
            adapter.login_path = str(Path(config_dir).parent / "credentials" / "antigravity.login")
        if config_dir and adapter.installed:
            adapter.load_accepted(Path(config_dir) / (adapter.tool + ".accepted.json"))
            if hasattr(adapter, "load_tools"):
                adapter.load_tools(Path(config_dir) / "antigravity.json")
        if adapter.installed and os.path.exists(adapter.credential_source()):
            out[adapter.tool] = adapter
    return out
