"""Remaining provider quota for the page header (v5.15.7, D37).

The header shows, for each formal tool installed on this machine, how much of
the account's 5-hour and weekly allowance is left. It is a convenience reading
kept apart from the per-account quota snapshots of §6.6: nothing here is
stored, nothing here feeds preflight, approval or scheduling, and the switch
of D6 does not govern it. Each reading asks the tool's own CLI under the
user's normal login and starts no model turn.

Since v5.24.13 Claude and Codex are first asked directly (D87): the access
token of the CLI's own login is read from where the CLI keeps it and sent, to
the provider that issued it and nowhere else, in one GET for the account's
usage. That answers in well under a second where the CLI takes many. The token
is held only for that request: never stored, logged or returned. Whenever the
direct reading gives no windows, for any reason, the CLI is asked as before.
"""

import base64
import copy
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

TTL = 120          # seconds a reading is served from memory
MIN_GAP = 10       # a forced refresh still reuses a reading younger than this
READ_SECONDS = 45  # limit for one CLI
AUTH_SECONDS = 15  # limit for asking a CLI whether it is logged in
API_SECONDS = 10   # limit for one direct request to a provider
FIRST_WAIT = 1.5   # seconds one request waits, at most, for the next reading of a refresh
ARRIVAL_GRACE = 0.15  # once a reading has arrived, how long to wait for others arriving with it
MAX_STALE_SECONDS = 600  # expire fallback cached windows after 10 minutes of consecutive failures (M516-008)

# After "% used" the line may carry more segments ("· 52m of 5h", "· day 5 of 7") before "· resets ...".
CLAUDE_LINE = re.compile(r"^Current (session|week)(?: \(([^)]*)\))?:\s*(\d+(?:\.\d+)?)% used(.*)$", re.M)
CLAUDE_RESETS = re.compile(r"·\s*resets (.+?)\s*$")


def _pct(value):
    return max(0, min(100, int(round(float(value)))))


def _number(value, low, high):
    """A real number within [low, high]. A boolean, NaN, an infinity or anything outside the
    range is not a reading: its window is left out, never drawn as empty or full (M51511-007)."""
    return (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
            and low <= value <= high)


def parse_claude(text):
    """Windows from the text of `claude -p /usage` ("Current session: 96% used · resets ...")."""
    out = []
    for kind, scope, used, tail in CLAUDE_LINE.findall(text or ""):
        resets = CLAUDE_RESETS.search(tail)
        per_model = kind == "week" and bool(scope) and scope.lower() != "all models"
        window = {"key": "5h" if kind == "session" else "week", "left": _pct(100 - float(used)), "main": not per_model}
        if per_model:
            window["name"] = scope
        if resets:
            window["resets"] = resets.group(1)
        out.append(window)
    return out


CODEX_WINDOWS = {300: "5h", 10080: "week"}       # minutes, as account/rateLimits/read reports them


def parse_codex(answer):
    """Windows from the reply to account/rateLimits/read, as the Codex quota driver prints it."""
    if not isinstance(answer, dict) or answer.get("error") or not isinstance(answer.get("result"), dict):
        return []
    limits = answer["result"].get("rateLimits") or {}
    out = []
    for slot in ("primary", "secondary"):
        w = limits.get(slot)
        if not isinstance(w, dict) or not _number(w.get("usedPercent"), 0, 100):
            continue
        key = CODEX_WINDOWS.get(w.get("windowDurationMins")) if _number(w.get("windowDurationMins"), 1, 10 ** 6) else None
        if key is None:                      # a window of unknown length is not called "5 hours" or "weekly"
            continue
        window = {"key": key, "left": _pct(100 - w["usedPercent"]), "main": True}
        resets = w.get("resetsAt")
        if _number(resets, 1, 10 ** 12):
            window["resets_at"] = int(resets)
        out.append(window)
    return out


def parse_groups(groups):
    """Windows from quota groups shaped like `agy usage --json`. The first group is the one the header number follows."""
    out = []
    for index, group in enumerate(groups if isinstance(groups, list) else []):
        buckets = group.get("buckets") if isinstance(group, dict) else None
        five_hour = lambda b: str(b.get("window") or b.get("id") or "").endswith("5h")
        for b in sorted((b for b in buckets or [] if isinstance(b, dict)), key=lambda b: not five_hour(b)):
            fraction = b.get("remaining_fraction")
            if not _number(fraction, 0, 1):
                continue
            window = {"key": "5h" if five_hour(b) else "week", "left": _pct(fraction * 100), "main": index == 0,
                      "name": str(group.get("name") or "")}
            if isinstance(b.get("reset_time"), str):
                try:
                    window["resets_at"] = int(datetime.fromisoformat(b["reset_time"].replace("Z", "+00:00")).timestamp())
                except ValueError:
                    pass
            out.append(window)
    return out


def _env():
    env = os.environ.copy()
    env.pop("CLAUDECODE", None)          # allow a start from inside a Claude Code terminal
    env.update(NO_COLOR="1", FORCE_COLOR="0")
    return env


def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2)
    except Exception:
        pass


class CommandFailed(RuntimeError):
    """A reader's command exited non-zero; `stderr` keeps what it said, for telling a missing login apart."""

    def __init__(self, message, stderr=""):
        super().__init__(message)
        self.stderr = stderr


def _run(argv):
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                            env=_env(), cwd=tempfile.gettempdir(), start_new_session=True)
    try:
        out, _err = proc.communicate(timeout=READ_SECONDS)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        raise
    except BaseException:
        _kill_group(proc)
        raise
    if proc.returncode != 0:
        raise CommandFailed("usage command exited with %d" % proc.returncode, _err.decode("utf-8", "replace"))
    return out.decode("utf-8", "replace")


class NotLoggedIn(Exception):
    """The tool's CLI says it has no login, so there is no quota to read."""


def _status(argv):
    """(stdout, stderr) of a login-status command. These exit non-zero when logged out, so the exit code is not checked."""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, env=_env(), cwd=tempfile.gettempdir(), start_new_session=True)
    try:
        out, err = proc.communicate(timeout=AUTH_SECONDS)
    except BaseException:
        _kill_group(proc)
        raise
    return out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _asked(question, exe):
    """A login question's answer; a question that itself fails reads as False, leaving the reading "unreadable"."""
    try:
        return question(exe)
    except Exception:
        return False


def claude_logged_out(exe):
    """True only when `claude auth status` itself answers loggedIn: false; anything else (no answer,
    other text) reads as False."""
    try:
        status = json.loads(_status([exe, "auth", "status"])[0])
    except ValueError:
        return False
    return isinstance(status, dict) and status.get("loggedIn") is False


def codex_logged_out(exe):
    """True only when `codex login status` itself says "Not logged in"."""
    return "not logged in" in "\n".join(_status([exe, "login", "status"])).lower()


def read_claude(exe):
    payload = json.loads(_run([exe, "-p", "/usage", "--output-format", "json", "--no-session-persistence"]))
    windows = ([] if not isinstance(payload, dict) or payload.get("is_error") is True
               else parse_claude(str(payload.get("result") or "")))
    if not windows:   # without a login /usage still exits 0, printing a cost summary with no windows in it
        if _asked(claude_logged_out, exe):
            raise NotLoggedIn("claude")
    return windows


def read_codex(exe):
    from .delegate_adapters import _CODEX_QUOTA_DRIVER
    try:
        windows = parse_codex(json.loads(_run([sys.executable, "-I", "-c", _CODEX_QUOTA_DRIVER, exe, "25"])))
    except Exception:
        if _asked(codex_logged_out, exe):
            raise NotLoggedIn("codex")
        raise
    if not windows and _asked(codex_logged_out, exe):
        raise NotLoggedIn("codex")
    return windows


AGY_SIGN_IN = re.compile(r"(?i)\bplease sign in\b")


def read_antigravity(exe):
    try:
        data = json.loads(_run([exe, "--no-server", "usage", "--json"]))
    except CommandFailed as exc:   # agy 1.6.3 without a login: exit 1, "Please sign in to view account usage."
        if AGY_SIGN_IN.search(exc.stderr):
            raise NotLoggedIn("antigravity")
        raise
    return parse_groups((((data.get("command") or {}).get("data") or {}).get("groups")))


# ---- direct readings (D87) ----

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
USER_AGENT = "AI-Arena"                 # says who is asking; no other client's name is borrowed
CLAUDE_KEYCHAIN = "Claude Code-credentials"
TOKEN_MARGIN = 60                       # seconds: a token this close to expiry is left to the CLI, which renews it


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the Authorization header to another address; refuse it."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def _get_json(url, headers):
    request = urllib.request.Request(url, headers=dict(headers, Accept="application/json"))
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=API_SECONDS) as response:
        return json.loads(response.read(1 << 20).decode("utf-8", "replace"))


def _epoch(value):
    """Epoch seconds from a number (seconds or milliseconds) or an ISO time; None when it is neither."""
    if _number(value, 1, 10 ** 13):
        return int(value / 1000 if value > 10 ** 10 else value)
    if isinstance(value, str) and value.strip():
        try:
            return int(datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp())
        except ValueError:
            return None
    return None


def parse_claude_api(data):
    """Windows from the usage answer of Claude's OAuth API: five_hour, seven_day, and per-model weekly limits."""
    if not isinstance(data, dict):
        return []
    out = []

    def add(key, raw, used_field, name=None):
        if not isinstance(raw, dict) or not _number(raw.get(used_field), 0, 100):
            return
        window = {"key": key, "left": _pct(100 - raw[used_field]), "main": name is None}
        if name is not None:
            window["name"] = name
        resets = _epoch(raw.get("resets_at"))
        if resets:
            window["resets_at"] = resets
        out.append(window)

    add("5h", data.get("five_hour"), "utilization")
    add("week", data.get("seven_day"), "utilization")
    scoped = [limit for limit in (data.get("limits") or []) if isinstance(limit, dict) and limit.get("kind") == "weekly_scoped"]
    for limit in scoped:
        model = ((limit.get("scope") or {}).get("model") or {}) if isinstance(limit.get("scope"), dict) else {}
        name = str(model.get("display_name") or "").strip() if isinstance(model, dict) else ""
        if name:
            add("week", limit, "percent", name)
    if not any("name" in w for w in out):         # older answers name the per-model weeks as fields
        for field, name in (("seven_day_opus", "Opus"), ("seven_day_sonnet", "Sonnet")):
            add("week", data.get(field), "utilization", name)
    return out


def parse_codex_api(data):
    """Windows from the usage answer of the ChatGPT backend, through the same rules as the app-server's answer."""
    limit = data.get("rate_limit") if isinstance(data, dict) else None
    if not isinstance(limit, dict):
        return []
    slots = {}
    for slot, field in (("primary", "primary_window"), ("secondary", "secondary_window")):
        raw = limit.get(field)
        if isinstance(raw, dict):
            seconds = raw.get("limit_window_seconds")
            slots[slot] = {"usedPercent": raw.get("used_percent"),
                           "windowDurationMins": math.ceil(seconds / 60) if _number(seconds, 1, 10 ** 8) else None,
                           "resetsAt": raw.get("reset_at")}
    return parse_codex({"result": {"rateLimits": slots}})


def _claude_login_texts():
    """What the Claude CLI's own login store holds, newest place first: the macOS Keychain, then its file."""
    if sys.platform == "darwin":
        try:
            done = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", CLAUDE_KEYCHAIN, "-w"],
                                  capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
            if done.returncode == 0:
                yield done.stdout
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        yield (Path.home() / ".claude" / ".credentials.json").read_text(encoding="utf-8")
    except OSError:
        pass


def claude_token():
    """The access token of the Claude CLI's login when it is present and not about to expire, else None.
    With CLAUDE_CONFIG_DIR set the CLI keeps its login elsewhere, so the direct reading is skipped."""
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        return None
    for text in _claude_login_texts():
        try:
            login = json.loads(text).get("claudeAiOauth")
        except (ValueError, AttributeError):
            continue
        if not isinstance(login, dict) or not isinstance(login.get("accessToken"), str) or not login["accessToken"]:
            continue
        expires = login.get("expiresAt")
        if _number(expires, 1, 10 ** 14) and expires / 1000 > time.time() + TOKEN_MARGIN:
            return login["accessToken"]
    return None


def _jwt_expiry(token):
    try:
        body = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))).get("exp")
    except Exception:
        return None


def codex_token():
    """(access token, account id) of a ChatGPT login in the Codex home, or None: an API-key login has no
    such usage, and a token that is expired, or whose expiry cannot be read, is left to the CLI."""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        auth = json.loads((home / "auth.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    if not isinstance(tokens, dict) or auth.get("OPENAI_API_KEY"):
        return None
    token = tokens.get("access_token")
    if not isinstance(token, str) or not token:
        return None
    expires = _jwt_expiry(token)
    if not _number(expires, 1, 10 ** 12) or expires <= time.time() + TOKEN_MARGIN:
        return None
    account = tokens.get("account_id")
    return token, account if isinstance(account, str) and account else None


def claude_api_windows():
    token = claude_token()
    if not token:
        return []
    return parse_claude_api(_get_json(CLAUDE_USAGE_URL, {"Authorization": "Bearer " + token,
                                                         "anthropic-beta": "oauth-2025-04-20",
                                                         "User-Agent": USER_AGENT}))


def codex_api_windows():
    login = codex_token()
    if not login:
        return []
    headers = {"Authorization": "Bearer " + login[0], "User-Agent": USER_AGENT, "OpenAI-Beta": "codex-1",
               "originator": "ai-arena"}
    if login[1]:
        headers["ChatGPT-Account-Id"] = login[1]
    return parse_codex_api(_get_json(CODEX_USAGE_URL, headers))


def direct_first(direct, cli):
    """A reader that tries the direct reading and, when it gives no windows for whatever reason (no
    login, an expired token, a refusal, no network, a changed answer), asks the CLI as before. So the
    direct path can only make a reading faster; what a failure means is still decided by the CLI path."""
    def read(exe):
        try:
            windows = direct()
        except Exception:
            windows = []
        return windows or cli(exe)
    return read


CLI_READERS = {"claude": direct_first(claude_api_windows, read_claude),
               "codex": direct_first(codex_api_windows, read_codex),
               "antigravity": read_antigravity}


def readers_for(adapters):
    """One reader per tool. A test adapter answers from its scripted quota; a real one asks its CLI."""
    out = {}
    for tool, adapter in (adapters or {}).items():
        if getattr(adapter, "test_only", False):
            out[tool] = lambda a=adapter: parse_groups(json.loads(_run(a.quota_argv())).get("groups"))
        elif tool in CLI_READERS and getattr(adapter, "exe", ""):
            out[tool] = lambda a=adapter, read=CLI_READERS[tool]: read(a.exe)
    return out


class HeaderUsage:
    """Cached readings: {tool: {"windows": [...], "checked_at": float} | {"error": str}}.

    A tool whose reading fails keeps its last good windows, marked stale. Kept in memory only.

    A refresh reads every tool at once and each reading is published as it arrives (v5.24.19): `read`
    answers once a reading comes in (v5.24.26; at most FIRST_WAIT later), naming the tools still being read
    under "pending". The caller asks again for those; a later call joins the round, it never starts another.
    """

    def __init__(self, adapters, readers=None):
        self.readers = readers_for(adapters) if readers is None else dict(readers)
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)
        self.at = 0.0            # when the last round finished
        self.tools = {}
        self.pending = set()     # tools of the round in flight that have not answered yet
        self.arrivals = 0        # readings published so far, so a waiting request can tell that one came in
        self.round = 0
        self.started = 0.0       # monotonic start of the round in flight

    def _settle(self, tool, now, round_id):
        """Publish one tool's reading. Call with the lock held."""
        if round_id != self.round or tool not in self.pending:
            return               # an answer from a round already given up on
        old = self.tools.get(tool) or {}
        checked_at = old.get("checked_at")
        if ("error" in now and now["error"] != "not_logged_in" and old.get("windows")
                and isinstance(checked_at, (int, float))
                and time.time() - checked_at <= MAX_STALE_SECONDS):
            now = dict(old, error=now["error"], stale=True)
        self.tools[tool] = now
        self.pending.discard(tool)
        self.arrivals += 1
        if not self.pending:
            self.at = time.time()
        self.changed.notify_all()

    def _probe(self, tool, reader, round_id):
        try:
            windows = reader()
            now = {"windows": windows, "checked_at": time.time()} if windows else {"error": "unreadable"}
        except NotLoggedIn:        # a definite answer: shown as such, and never papered over by an older reading
            now = {"error": "not_logged_in"}
        except Exception as exc:  # no login, a timeout or a changed output format must not break the page
            now = {"error": type(exc).__name__}
        with self.changed:
            self._settle(tool, now, round_id)

    def read(self, force=False, wait=None):
        with self.changed:
            if self.pending and time.monotonic() - self.started > READ_SECONDS + 5:
                for tool in sorted(self.pending):          # a reader that never came back
                    self._settle(tool, {"error": "timeout"}, self.round)
            if not self.pending:
                if self.tools and time.time() - self.at < (MIN_GAP if force else TTL):
                    return {"tools": copy.deepcopy(self.tools)}
                self.round += 1
                self.started = time.monotonic()
                self.pending = set(self.readers)
                self.tools = {tool: value for tool, value in self.tools.items() if tool in self.readers}
                if not self.pending:
                    self.at = time.time()
                for tool, reader in self.readers.items():
                    threading.Thread(target=self._probe, args=(tool, reader, self.round), daemon=True).start()
            if wait is not None:       # the caller wants the whole round, up to `wait` seconds
                self.changed.wait_for(lambda: not self.pending, timeout=wait)
            else:                      # answer as soon as a reading comes in (v5.24.26), at most FIRST_WAIT later
                seen = self.arrivals
                self.changed.wait_for(lambda: not self.pending or self.arrivals != seen, timeout=FIRST_WAIT)
                if self.pending:
                    self.changed.wait_for(lambda: not self.pending, timeout=ARRIVAL_GRACE)
            out = {"tools": copy.deepcopy(self.tools)}
            if self.pending:
                out["pending"] = sorted(self.pending)
            return out
