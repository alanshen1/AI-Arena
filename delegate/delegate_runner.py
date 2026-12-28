"""One model invocation: adapter, isolated call directory, launch handshake,
bounded reaping (spec §6.5, §8.4). Delegate owns this loop; it never calls
Compare's exec_tool.
"""
import ctypes
import ctypes.util
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

LAUNCHPAD = str(Path(__file__).resolve().parent / "delegate_launchpad.py")
IDENTITY_WAIT = 10.0
KILL_GRACE = 3.0
_BOOT_ID = None


def host_boot_id():
    """Kernel boot UUID of this host, used to distinguish live locks from reboots (§6.5, §8.4)."""
    global _BOOT_ID
    if _BOOT_ID is not None:
        return _BOOT_ID
    if sys.platform == "darwin":
        try:
            libc = ctypes.CDLL(ctypes.util.find_library("c"))
            buf = ctypes.create_string_buffer(64)
            size = ctypes.c_size_t(64)
            if libc.sysctlbyname(b"kern.bootsessionuuid", buf, ctypes.byref(size), None, 0) == 0:
                _BOOT_ID = buf.value.decode("ascii", "ignore").strip()
                return _BOOT_ID
        except OSError:
            pass
    try:
        _BOOT_ID = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        _BOOT_ID = ""
    return _BOOT_ID


class PromptTooLarge(Exception):
    """Raised by ``Adapter.argv`` when this tool cannot take a prompt of this size.
    The call fails before anything is launched, so it is not charged; sending the
    same prompt again cannot work."""


# How the tools say that they do not accept an option. After a CLI update a flag this
# service passes can be renamed or dropped; the call then dies at once and used to be filed
# under the catch-all ``tool_error``, with nothing saying which flag. Recognising the text
# only names the cause. Nothing is retried with other flags: a second launch is a second,
# charged call, and different flags are a different, unadmitted configuration.
# "sampled" lines were taken from the real tool on 2026-12-21; the others are the standard
# wording of the same argument parser and have not been seen from the tool itself.
OPTION_REJECTIONS = tuple((re.compile(pattern), kind) for pattern, kind in (
    (r"error: unknown option '(?P<opt>-[^']*)'", "unknown_option"),                 # Claude 2.1.332, sampled
    (r"error: option '(?P<opt>-[^' ,]*)[^']*' argument missing", "missing_value"),    # Claude 2.1.332, sampled
    (r"error: option '(?P<opt>-[^' ,]*)[^']*' argument '[^']*' is invalid", "invalid_value"),
    (r"error: unexpected argument '(?P<opt>-[^']*)' found", "unknown_option"),       # Codex 0.177.4, sampled
    (r"error: invalid value '[^']*' for '(?P<opt>-[^' ]*)", "invalid_value"),
    (r"error: a value is required for '(?P<opt>-[^' ]*)", "missing_value"),
    (r"flags? provided but not defined: (?P<opt>-[^\s:]+)", "unknown_option"),        # agy 1.6.1, sampled
    (r"invalid value \"[^\"]*\" for flag (?P<opt>-[^\s:]+)", "invalid_value"),
    (r"flag needs an argument: (?P<opt>-[^\s:]+)", "missing_value"),
))


def rejected_option(stderr):
    """``{"option", "kind"}`` when the start of ``stderr`` is a tool refusing an option,
    else None. An argument parser complains before anything else is printed, so only the
    first lines are read."""
    head = (stderr or "")[:2048]
    for pattern, kind in OPTION_REJECTIONS:
        found = pattern.search(head)
        if found:
            return {"option": found.group("opt"), "kind": kind}
    return None


def classify_rejection(result, exit_code, stderr):
    """Turn a failed call into ``cli_option_rejected`` when its tool refused an option.
    Only for a call that failed and exited non-zero: a successful reply is never reread."""
    if result.get("ok") or exit_code in (0, None):
        return result
    hit = rejected_option(stderr)
    if hit is None:
        return result
    return dict(result, ok=False, error="cli_option_rejected", text="", option=hit["option"], rejection=hit["kind"])


class Adapter:
    """What the engine needs to know about a tool. Real adapters must pass
    admission tests before ``verified`` lists any access level."""

    tool = ""
    verified = frozenset()          # of "text_only", "read_files"
    model_evidence = False          # can it prove the actual model?
    test_only = False
    probe_access = frozenset()      # access levels a model probe can verify
    quota_source = False            # has a structured, official quota source

    def argv(self, call):
        raise NotImplementedError

    def parse(self, stdout, exit_code):
        raise NotImplementedError

    def prepare(self, call_dir):
        """Project the minimum credentials into this call's own directory and
        return extra environment variables. Never logs or returns a secret."""
        return {}

    def cleanup(self, call_dir):
        """Remove projected credentials once the process is reaped."""

    def secret_markers(self, call_dir):
        """Return secret strings (kept in memory only) to detect accidental credential echo."""
        return ()

    def fingerprint(self):
        """Identity a capability record is bound to. Any change voids it."""
        raise NotImplementedError

    def probe_argv(self, access, model):
        raise NotImplementedError

    def probe_ok(self, stdout, exit_code, access):
        raise NotImplementedError

    def quota_argv(self, call_dir=None):
        raise NotImplementedError

    def parse_quota(self, stdout):
        """Return [{"pool": str, "windows": [{"id", "remaining_fraction", "reset_time"}]}].
        Raise QuotaError when the tool answered and the answer is a named refusal."""
        raise NotImplementedError

    def quota_account(self, fingerprint=None):
        """Key the quota switch and snapshots are stored under. The default is the
        config fingerprint; an adapter with a stable account id may return that instead.
        ``fingerprint`` is one the caller already holds, for a caller that must not compute it."""
        return (fingerprint or self.fingerprint())["config_fingerprint"]


class QuotaError(Exception):
    """The tool replied, and the reply says why there is no reading (R02)."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class FakeAdapter(Adapter):
    """Drives a scripted stand-in CLI. For tests and demos only: it never
    reaches a model, and results it produces prove nothing about a real tool."""

    verified = frozenset(("text_only", "read_files"))
    model_evidence = True
    test_only = True

    probe_access = frozenset(("text_only", "read_files"))
    quota_source = True
    has_stable_account_id = True

    def __init__(self, tool, command, preverified=True, account="test-account"):
        self.tool = tool
        self.command = list(command)
        self.account = account
        if not preverified:
            self.verified = frozenset()     # must be earned through a probe

    def fingerprint(self):
        return {"version": "fake-1", "exe_fingerprint": "fake", "flags_hash": "fake",
                "config_fingerprint": "fake:%s:%s" % (self.tool, self.account)}

    def probe_argv(self, access, model):
        return self.command + ["--tool", self.tool, "--model", model, "--probe", access]

    def probe_ok(self, stdout, exit_code, access):
        return exit_code == 0 and stdout.decode("utf-8", "replace").strip() == "PROBE_OK " + access

    def quota_argv(self, call_dir=None):
        return self.command + ["--tool", self.tool, "--quota"]

    def parse_quota(self, stdout):
        data = json.loads(stdout.decode("utf-8"))
        return [{"pool": g["name"], "windows": g["buckets"]} for g in data["groups"]]

    def argv(self, call):
        return self.command + ["--tool", self.tool, "--model", call["model"]]

    def parse(self, stdout, exit_code, call_dir=None):
        # Lines the stand-in CLI prints as events on the way are not part of its reply.
        text = "\n".join(line for line in stdout.decode("utf-8", "replace").splitlines()
                         if not line.startswith('{"activity": true')).strip()
        if exit_code != 0:
            return {"ok": False, "error": "tool_error", "text": text}
        if not text:
            return {"ok": False, "error": "empty_output", "text": ""}
        actual = None
        if call_dir is not None:
            argv_path = Path(call_dir) / "argv.json"
            if argv_path.exists():
                try:
                    argv = json.loads(argv_path.read_text(encoding="utf-8"))
                    if "--model" in argv:
                        actual = argv[argv.index("--model") + 1]
                except (OSError, ValueError, IndexError):
                    pass
        return {"ok": True, "text": text, "actual_model": actual}


def make_call_dir(call_dir):
    call_dir = Path(call_dir)
    for sub in ("home", "tmp", "work"):
        (call_dir / sub).mkdir(parents=True, exist_ok=True)
    return call_dir.resolve()


def prepare_call_dir(call_dir, argv, prompt, env=None):
    call_dir = make_call_dir(call_dir)
    (call_dir / "argv.json").write_text(json.dumps(argv), encoding="utf-8")
    (call_dir / "prompt.txt").write_text(prompt, encoding="utf-8")
    return call_dir


def child_env(call_dir):
    """Minimal environment. No service token, session or control channel."""
    call_dir = Path(call_dir)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(call_dir / "home"),
           "TMPDIR": str(call_dir / "tmp"), "LANG": "en_US.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
    return env


class Launch:
    """Handshake object. ``start`` spawns the launchpad, ``go`` releases it."""

    def __init__(self, call_dir, env=None):
        self.call_dir = Path(call_dir)
        self.env = dict(env or {})          # kept in memory only: it may carry a credential
        self.proc = None
        self.identity = None
        self._lock = threading.Lock()
        self._stopped = False
        self._sent_go = False

    def start(self):
        out = open(self.call_dir / "stdout.bin", "wb")
        err = open(self.call_dir / "stderr.bin", "wb")
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-B", LAUNCHPAD, str(self.call_dir)],
                stdin=subprocess.PIPE, stdout=out, stderr=err, cwd=str(self.call_dir / "work"),
                env=dict(child_env(self.call_dir), **self.env), start_new_session=True, close_fds=True)
        finally:
            out.close(); err.close()
            self.env = {}
        deadline = time.time() + IDENTITY_WAIT
        path = self.call_dir / "identity.json"
        while time.time() < deadline:
            if path.exists():
                self.identity = json.loads(path.read_text())
                return self.identity
            if self.proc.poll() is not None:
                break
            time.sleep(0.01)
        self.abort()
        return None

    def go(self):
        """Send GO only if no stop/cancel arrived first (§8.4)."""
        with self._lock:
            if self._stopped or self._sent_go or self.proc is None:
                return False
            try:
                self.proc.stdin.write(b"G")
                self.proc.stdin.close()
                self._sent_go = True
                return True
            except OSError:
                return False        # stopped between the ledger commit and GO; stays counted

    def abort(self):
        """Stop before GO: the target never ran."""
        with self._lock:
            self._stopped = True
            if self.proc and self.proc.stdin:
                try:
                    self.proc.stdin.close()
                except OSError:
                    pass
        return self.reap(timeout=KILL_GRACE)

    def wait(self, timeout):
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def terminate(self):
        """Bounded stop of the whole process group. Returns True once it is gone."""
        with self._lock:
            self._stopped = True
            if self.proc and self.proc.stdin and not self._sent_go:
                try:
                    self.proc.stdin.close()
                except OSError:
                    pass
        return self.reap(timeout=0)

    def reap(self, timeout):
        """Stop the leader if it is still running, then end whatever is left of its
        process group. True only once the whole group is gone."""
        if self.proc is None:
            return True
        code = self.wait(timeout) if timeout else self.proc.poll()
        if code is None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(self.proc.pid, sig)
                except ProcessLookupError:
                    break
                except PermissionError:
                    return False
                if self.wait(KILL_GRACE) is not None:
                    break
            else:
                return False
        return self.sweep()

    def sweep(self):
        """The leader has exited. It was started as the leader of its own session and
        process group, so what it left behind (a helper, an MCP server, a shell) is
        still in that group and still sees this call's directory. End it, SIGTERM
        first. True once no process is left in the group."""
        if self.proc is None:
            return True
        pgid = self.proc.pid

        def empty():
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                return None                 # something is there that we may not signal
            return False
        state = empty()
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if state is not False:
                break
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                return True
            except PermissionError:
                return False
            deadline = time.time() + KILL_GRACE
            while True:
                state = empty()
                if state is not False or time.time() >= deadline:
                    break
                time.sleep(0.02)
        return state is True

    def end(self, code):
        """After ``wait``: stop a call that timed out (``code`` is None), or clear up
        behind one that exited. True once leader and group are both gone."""
        return self.terminate() if code is None else self.sweep()

    def stdout(self):
        return (self.call_dir / "stdout.bin").read_bytes()


def exit_evidence(call_dir, identity, *, allow_missing_lock=False):
    """Machine evidence that a launched process tree is gone: host_boot_id matches
    (or reboot occurred), the pid and its process group no longer exist, and
    ``launcher.lock`` can be taken. A user's word is never enough to clear an unknown exit."""
    import fcntl

    def gone(fn, target):
        if target is None:
            return allow_missing_lock
        try:
            fn(target, 0)
            return False
        except ProcessLookupError:
            return True
        except (PermissionError, TypeError, OSError):
            return False
    identity = identity or {}
    cur_boot = host_boot_id()
    rec_boot = identity.get("host_boot_id") or ""
    same_boot = bool(cur_boot and rec_boot and cur_boot == rec_boot)
    rebooted = bool(cur_boot and rec_boot and cur_boot != rec_boot)
    if rebooted:
        pid_gone, group_gone = True, True
        lock_free = True
    else:
        pid_gone = gone(os.kill, identity.get("pid"))
        group_gone = gone(os.killpg, identity.get("pgid"))
        lock_path = os.path.join(str(call_dir), "launcher.lock")
        lock_free = False
        if not os.path.exists(lock_path):
            lock_free = bool(allow_missing_lock)
        else:
            try:
                fd = os.open(lock_path, os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    lock_free = True
                except OSError:
                    pass
                finally:
                    os.close(fd)
            except OSError:
                pass
    boot_ok = same_boot or rebooted or (not rec_boot and not allow_missing_lock)
    return {"pid_gone": pid_gone, "group_gone": group_gone, "lock_free": lock_free,
            "same_boot": same_boot, "rebooted": rebooted,
            "checked_at": time.time(), "ok": boot_ok and pid_gone and group_gone and lock_free}


# ---------------------------------------------------------------- OS sandbox (macOS seatbelt)
SANDBOX_EXEC = "/usr/bin/sandbox-exec"


def sandbox_profile(call_dir, read_allow=(), deny_sockets=(), own_loopback=False, deny_ports=()):
    """Profile for a text-only call. Even if a model manages to invoke a local
    tool, the process tree cannot read user files, write outside work/tmp/home
    in its own call directory, listen externally, or reach control ports."""
    q = lambda p: '"%s"' % str(p).replace("\\", "\\\\").replace('"', '\\"')
    root = os.path.realpath(str(call_dir))
    write_dirs = [q(os.path.join(root, sub)) for sub in ("work", "tmp", "home")]
    allow = [q(root)] + [q(os.path.realpath(p)) for p in read_allow]
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        "(allow file-write* %s (literal \"/dev/null\") (literal \"/dev/zero\") "
        "(literal \"/dev/tty\") (literal \"/dev/dtracehelper\") (regex #\"^/dev/fd/\"))"
        % " ".join("(subpath %s)" % d for d in write_dirs),
        "(deny file-read-data (subpath \"/Users\") (subpath \"/Volumes\") (subpath \"/private/tmp\") "
        "(subpath \"/private/var/tmp\") (subpath \"/private/var/folders\") (subpath \"/Library/Keychains\"))",
        "(allow file-read-data %s)" % " ".join("(subpath %s)" % a for a in allow),
        # The profile starts from "allow default", which leaves system services reachable.
        # The pasteboard is one of them and holds whatever the user copied last. No call
        # needs it. Measured on 2026-12-21: without this line a sandboxed shell read the
        # pasteboard in full; with it, nothing, and HTTPS still worked. Any change to this
        # profile changes what a tool was admitted under: bump CliAdapter.flags_version.
        "(deny mach-lookup (global-name \"com.apple.pasteboard.1\"))",
    ]
    ports = sorted({int(p) for p in deny_ports if isinstance(p, int) and p > 0})
    if own_loopback:
        # The CLI runs an embedded TCP server on an ephemeral loopback port and talks
        # to itself. macOS Seatbelt's `(local tcp "localhost:*")` permits TCP loopback
        # binds while blocking UDP/non-TCP binds, non-call-dir Unix socket binds, and
        # named control ports; note SBPL cannot distinguish 0.0.0.0 from 127.0.0.1 at
        # bind time (documented in D28).
        sock_dirs = " ".join("(subpath %s)" % q(os.path.join(root, sub)) for sub in ("tmp", "home"))
        lines += [
            "(deny network-bind)",
            "(allow network-bind (local tcp \"localhost:*\"))",
            "(allow network-bind %s)" % sock_dirs,
            "(deny network-inbound)",
            "(allow network-inbound (local tcp \"localhost:*\"))",
        ]
        lines += ["(deny network-outbound (remote ip \"localhost:%d\"))" % p for p in ports]
        lines += ["(deny network-bind (local ip \"localhost:%d\"))" % p for p in ports]
    else:
        lines += ["(deny network-bind)", "(deny network-inbound)",
                  "(deny network-outbound (remote ip \"localhost:*\"))"]
    for sock in deny_sockets:
        lines.append("(deny network-outbound (remote unix-socket (subpath %s)))" % q(os.path.realpath(sock)))
    return "\n".join(lines) + "\n"


def sandboxed(call_dir, argv, read_allow=(), deny_sockets=(), own_loopback=False, deny_ports=()):
    """Write the profile into the call directory and wrap the command."""
    call_dir = Path(call_dir).resolve()
    profile = call_dir / "sandbox.sb"
    profile.write_text(sandbox_profile(call_dir, read_allow, deny_sockets, own_loopback, deny_ports),
                       encoding="utf-8")
    return [SANDBOX_EXEC, "-f", str(profile)] + list(argv)
