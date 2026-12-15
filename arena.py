#!/usr/bin/env python3
"""AI Arena — a local comparison desk: send one question to Claude / Codex / Antigravity in parallel,
stream the answers side by side, and keep history and scores.

Start:  double-click AI Arena.app (recommended), or python3 arena.py   # opens http://127.0.0.1:8765
        python3 arena.py --no-open --idle-exit                      # no browser; quits after 15 idle minutes
Environment variables: ARENA_PORT (port), ARENA_CONFIG (config path), ARENA_DB (database path)

The first run creates arena_config.json next to this script. Edit it to change each tool's command,
parser and color, or to add new tools (such as ollama or aider) without touching the code.
Data is stored in arena.db (SQLite). The interface is arena.html in the same folder
(the built-in copy is used when it is missing).
Needs only the Python 3.8+ standard library.
"""
import codecs, copy, glob, json, os, platform, random, re, zipfile, xml.etree.ElementTree as ET, secrets, shutil, tempfile, shlex, signal, sqlite3, subprocess, sys, threading, time, uuid, webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import mimetypes
import urllib.parse

HERE = Path(__file__).resolve().parent
CFG_PATH = Path(os.environ.get("ARENA_CONFIG", HERE / "arena_config.json"))
DB_PATH = Path(os.environ.get("ARENA_DB", HERE / "arena.db"))
ATTACH_DIR = Path(os.environ.get("ARENA_ATTACH", HERE / "attachments"))  # original attachment files and their extracted text
PORT = int(os.environ.get("ARENA_PORT", 8765))
TOKEN = secrets.token_urlsafe(24)  # regenerated on every start so other web pages cannot call the local API
IDLE_EXIT = "--idle-exit" in sys.argv  # set when started from the macOS app: quit some time after the page is closed
IDLE_SECS = int(os.environ.get("ARENA_IDLE_SECS", 900))
LAST_SEEN = time.time()
SRV = None

DEFAULT_CFG = {
    "version": 5,
    "workspace": "~/AI Arena",  # folder the tools run in when no working folder is set; all Arena sessions are kept here
    "judge_timeout": 900,  # seconds the scoring model may take; it reads every answer and may look things up, which often takes 3-5 minutes
    "timeout": 600,
    "idle_timeout": 180,  # default silence threshold: warn during an active Codex turn, stop otherwise
    "tools": {
        "claude": {
            "cmd": ["claude", "-p", "{prompt}", "--output-format", "stream-json",
                    "--verbose", "--include-partial-messages"],
            "parser": "claude_stream", "color": "#d97757", "auth_check": "claude",
            "package": "@anthropic-ai/claude-code",
            "login": "claude", "hint": "Follow the prompts to sign in, then type /exit",
            "resume_args": ["--resume", "{session}"], "add_dir_args": ["--add-dir", "{dir}"],
            "strip_env": ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"],
            "continue_app": "Claude Desktop", "continue_desktop": ["--desktop", "--resume", "{session}"],
            "continue_terminal": ["--resume", "{session}"],
            "system_prompt_args": ["--append-system-prompt", "{text}"],  # chat-mode instructions go here, not into the question
            "name_args": ["--name", "{name}"],  # session title shown in Claude Desktop and /resume
            "title_cmd": ["-p", "--model", "haiku", "--no-session-persistence", "{prompt}"],  # summarizes a question into that title
            "judge_args": ["--no-session-persistence"],  # when Claude is the scoring model, its calls are not kept as sessions
            "model_flag": "--model", "default_label": "Default (account default)",
            "effort_args": ["--effort", "{effort}"], "efforts": ["low", "medium", "high", "xhigh", "max"],
            "models": [{"id": "opus", "label": "Opus"}, {"id": "sonnet", "label": "Sonnet"},
                       {"id": "haiku", "label": "Haiku"}, {"id": "fable", "label": "Fable"}]},
        "codex": {"cmd": ["codex", "exec", "--json", "--skip-git-repo-check", "{prompt}"],
                  "parser": "codex_json", "color": "#10a37f", "auth_check": "codex",
                  "resume_args": ["resume", "{session}"], "resume_pos": "prompt",  # codex exec [options] resume <ID> <question>
                  "continue_app": "Codex App", "continue_url": "codex://threads/{session}",
                  "continue_terminal": ["resume", "{session}"],
                  "system_prompt_args": ["-c", "developer_instructions={toml_text}"],
                  "package": "@openai/codex",
                  "login": "codex login", "hint": "A browser opens; sign in with your ChatGPT account",
                  "model_flag": "-m", "default_label": "Default (recommended)",
                  # the models this account may use, as the Codex CLI last fetched them; the list below is only the
                  # fallback, since a model missing from the account's list is refused at run time
                  "models_file": "~/.codex/models_cache.json",
                  "effort_args": ["-c", "model_reasoning_effort=\"{effort}\""],
                  "efforts": ["minimal", "low", "medium", "high", "xhigh"],
                  "models": [{"id": "gpt-6.3-astra", "label": "GPT-6.3 Astra"},
                             {"id": "gpt-6.2-sol", "label": "GPT-6.2 Sol"}, {"id": "gpt-6.2-astra", "label": "GPT-6.2 Astra"},
                             {"id": "gpt-6.1-sol", "label": "GPT-6.1 Sol"}, {"id": "gpt-6.1-terra", "label": "GPT-6.1 Terra"},
                             {"id": "gpt-6-luna", "label": "GPT-6 Luna"}]},
        "openai": {"label": "OpenAI GPT", "cmd": ["openai-responses", "{prompt}"],
                   "transport": "openai_responses", "default_on": False, "color": "#087e84",
                   "model_flag": "--model", "default_label": "Default (GPT-6.3 Astra)",
                   "effort_args": ["--effort", "{effort}"], "efforts": ["low", "medium", "high", "xhigh"],
                   "models": [{"id": "gpt-6.3-astra", "label": "GPT-6.3 Astra"},
                              {"id": "gpt-6.2-sol", "label": "GPT-6.2 Sol"},
                              {"id": "gpt-6.2-astra", "label": "GPT-6.2 Astra"}]},
        "antigravity": {
            "label": "Antigravity", "cmd": ["agy", "-p", "{prompt}", "--output-format", "stream-json"],
            "parser": "agy_stream", "color": "#7b61ff", "auth_check": "antigravity",
            "resume_args": ["--conversation", "{session}"], "add_dir_args": ["--add-dir", "{dir}"],
            "continue_app": "Antigravity", "continue_antigravity": True,
            "continue_terminal": ["--conversation", "{session}"],
            "pty": True,  # agy -p can hang without a terminal, so it runs in a pseudo-terminal
            "install_script": "curl -fsSL https://antigravity.google/cli/install.sh | bash",
            "login": "agy", "hint": "Sign in with your Google account, then type /quit",
            "model_flag": "--model", "default_label": "Default (auto)",
            "effort_args": ["--effort", "{effort}"], "efforts": ["low", "medium", "high", "xhigh", "max"],
            "models_cmd": ["agy", "models"], "models": []},
        "grok": {"role": "judge",  # the scoring model; it does not compete
                 "label": "Grok", "cmd": ["grok", "--no-auto-update", "-p", "{prompt}", "--output-format", "plain"],
                 "color": "#475569", "auth_check": "grok", "install_script": "curl -fsSL https://x.ai/cli/install.sh | bash",
                 "login": "grok login", "hint": "A browser opens; sign in with your xAI / X account",
                 "model_flag": "-m", "default_label": "Default",
                 "models": [{"id": "grok-4.7", "label": "Grok 4.7"}, {"id": "grok-4.5", "label": "Grok 4.5"}]},
        "gemini": {"enabled": False,  # personal accounts stopped working on 2026-06-18; set to true if you have a paid Gemini API key
                   "cmd": ["gemini", "-p", "{prompt}"], "parser": "raw", "color": "#4285f4",
                   "package": "@google/gemini-cli",
                   "login": "gemini", "hint": "Choose Login with Google, then type /quit",
                   "model_flag": "-m", "default_label": "Default (Auto routing)",
                   "models": [{"id": "gemini-3.1-pro-preview", "label": "Gemini 3.1 Pro"},
                              {"id": "gemini-3-pro-preview", "label": "Gemini 3 Pro"},
                              {"id": "gemini-3-flash-preview", "label": "Gemini 3 Flash"},
                              {"id": "gemini-2.5-pro", "label": "Gemini 2.5 Pro"},
                              {"id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash"}]},
    },
}


# ---------------- Interface language ----------------
# All user-facing and model-facing text lives in locales/<code>.json (zh, en, ja, ...).
# The front end sends the language code in the X-Arena-Lang header; English is the fallback for missing keys.
LOCALE_DIR = Path(os.environ.get("ARENA_LOCALES", HERE / "locales"))
LANG_ORDER = ["zh", "en", "ja"]  # order of the language switch; other files are appended alphabetically


def load_locales():
    found = {}
    for f in sorted(LOCALE_DIR.glob("*.json")):
        try:
            found[f.stem] = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            print(f"[locales] skipped {f.name}: {e}", file=sys.stderr)
    if "en" not in found:
        sys.exit(f"AI Arena: {LOCALE_DIR / 'en.json'} is missing. Keep the locales folder next to arena.py.")
    return found


LOCALES = load_locales()
LANGS = [c for c in LANG_ORDER if c in LOCALES] + sorted(c for c in LOCALES if c not in LANG_ORDER)
PH_RE = re.compile(r"(?<!\{)\{(\w+)\}(?!\})")  # {name} placeholders; {{name}} is left alone


def norm_lang(value):
    v = (value or "").strip().lower()
    return next((c for c in LANGS if v == c or v.startswith(c + "-")), "en")


def loc(lang, section, key, default=None):
    for code in (lang, "en"):
        val = LOCALES.get(code, {}).get(section, {}).get(key)
        if val is not None:
            return val
    return default


def fmt(text, **kw):
    return PH_RE.sub(lambda m: str(kw[m.group(1)]) if m.group(1) in kw else m.group(0), text)


def M(lang, key, **kw):
    """Backend message (process log, errors) in the given language."""
    return fmt(loc(lang, "msg", key, key), **kw)


def MT(lang, key, **kw):
    """Text sent to the models (instructions, attachment and history templates)."""
    return fmt(loc(lang, "model", key, ""), **kw)


def parse_words(key):
    """A parse token (e.g. the word for "Answer") from every language, for reading model output."""
    out = []
    for d in LOCALES.values():
        v = d.get("parse", {}).get(key)
        out += v if isinstance(v, list) else [v] if v else []
    return list(dict.fromkeys(out))


def tool_text(lang, name, spec, field):
    """A tool's sign-in hint or default model label: the language file first, then the config."""
    return (loc(lang, "tools", name) or {}).get(field) or spec.get(field) or ""



def load_cfg():
    if not CFG_PATH.exists():
        CFG_PATH.write_text(json.dumps(DEFAULT_CFG, ensure_ascii=False, indent=2), encoding="utf-8")
    cfg = json.loads(CFG_PATH.read_text(encoding="utf-8"))
    tools = cfg.setdefault("tools", {})
    if "antigravity" not in tools:  # one-time migration: Gemini CLI personal tier ended -> Antigravity CLI
        migrated = {}
        for name, spec in tools.items():
            if name == "gemini":
                migrated["antigravity"] = copy.deepcopy(DEFAULT_CFG["tools"]["antigravity"])
                spec["enabled"] = False
            migrated[name] = spec
        migrated.setdefault("antigravity", copy.deepcopy(DEFAULT_CFG["tools"]["antigravity"]))
        cfg["tools"] = tools = migrated
        CFG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    if cfg.get("version", 1) < 2:  # v2: Codex / Antigravity switch to JSON output so the session ID is available for follow-ups
        old = {"codex": ["codex", "exec", "--skip-git-repo-check", "{prompt}"], "antigravity": ["agy", "-p", "{prompt}"]}
        for name, old_cmd in old.items():
            sp = tools.get(name)
            if sp and sp.get("cmd") == old_cmd:
                sp["cmd"] = list(DEFAULT_CFG["tools"][name]["cmd"])
                sp["parser"] = DEFAULT_CFG["tools"][name]["parser"]
        cfg["version"] = 2
        CFG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    if cfg.get("version", 1) < 3:  # v3: add Grok as the scoring model
        tools.setdefault("grok", copy.deepcopy(DEFAULT_CFG["tools"]["grok"]))
        cfg.setdefault("judge_timeout", DEFAULT_CFG["judge_timeout"])
        cfg["version"] = 3
        CFG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    if cfg.get("version", 1) < 4:  # v4: an effort hard-coded in the Codex command overrides "Default", and plain-text output has no session ID
        sp = tools.get("codex")
        if sp and sp.get("parser") == "raw" and sp.get("cmd", [])[:2] == ["codex", "exec"]:
            cmd, rest, i = sp["cmd"], [], 0
            while i < len(cmd):
                if cmd[i] in ("-c", "--config") and i + 1 < len(cmd) and cmd[i + 1].startswith("model_reasoning_effort="):
                    i += 2
                    continue
                rest.append(cmd[i])
                i += 1
            if rest == ["codex", "exec", "--skip-git-repo-check", "{prompt}"]:
                backup = CFG_PATH.with_name(CFG_PATH.stem + ".backup-v3.json")
                if not backup.exists():
                    backup.write_text(CFG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
                sp["cmd"] = list(DEFAULT_CFG["tools"]["codex"]["cmd"])
                sp["parser"] = DEFAULT_CFG["tools"]["codex"]["parser"]
        cfg["version"] = 4
        CFG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    if cfg.get("version", 1) < 5:  # v5: scoring took 75-285 s when it succeeded, so the old 300 s limit cut off about one review in six
        if cfg.get("judge_timeout") == 300:  # only the old default is raised; any other value was chosen by the user and stays
            cfg["judge_timeout"] = DEFAULT_CFG["judge_timeout"]
        cfg["version"] = 5
        CFG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    tools.setdefault("openai", copy.deepcopy(DEFAULT_CFG["tools"]["openai"]))
    for name, spec in tools.items():  # fill in new fields for older configs
        for k, v in DEFAULT_CFG["tools"].get(name, {}).items():
            spec.setdefault(k, copy.deepcopy(v))
    return cfg


def enabled_tools(cfg):  # competing tools (excluding the scoring model)
    return [n for n, sp in cfg["tools"].items() if sp.get("enabled", True) and sp.get("role") != "judge"]


def openai_ready():
    return bool(os.environ.get("ARENA_OPENAI_API_KEY", "").strip())


def judge_choices(cfg):
    """Tools that can score a round: the dedicated scoring model and every competing CLI tool.
    The OpenAI API column is left out: it is opt-in and billed per request."""
    return [n for n, sp in cfg["tools"].items()
            if sp.get("enabled", True) and sp.get("cmd") and sp.get("transport") != "openai_responses"]


def default_judge(cfg):
    return next((n for n, sp in cfg["tools"].items() if sp.get("role") == "judge" and sp.get("enabled", True)), None)


def judge_tool(cfg):
    """The scoring model chosen on the Setup page (setting judge_tool); Grok when none is chosen."""
    try:
        want = get_setting("judge_tool", "")
    except Exception:  # no database yet
        want = ""
    return want if want and want in judge_choices(cfg) else default_judge(cfg)


def parsed_output(spec, raw, lang="en"):
    """The answer text in a tool's raw output: tools with a JSON stream (claude, codex, agy) go through their parser."""
    make = PARSERS.get(spec.get("parser") or "")
    if not make:
        return raw
    parser = make(lang)
    return "".join(v for k, v in parser.feed(raw) + parser.flush() if k == "out")


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\x1b[=>78]")


class PtyText:
    """Turn pseudo-terminal output into plain text: strip ANSI codes, apply \r overwrites (progress animations), emit line by line."""

    def __init__(self):
        self.line = ""
        self.pending_cr = False

    def feed(self, txt):
        out = []
        for ch in ANSI_RE.sub("", txt):
            if ch == "\n":
                out.append(self.line + "\n")
                self.line, self.pending_cr = "", False
            elif ch == "\r":
                self.pending_cr = True
            else:
                if self.pending_cr:
                    self.line, self.pending_cr = "", False
                if ch >= " " or ch == "\t":
                    self.line += ch
        return "".join(out)

    def flush(self):
        rest, self.line = self.line, ""
        return rest


MODEL_CACHE = {}  # model lists read at runtime from models_cmd (e.g. agy models)
MODELS_FILE = Path(os.environ.get("ARENA_MODELS", HERE / "models_cache.json"))  # the last list read; used first at startup
SLUG_RE = re.compile(r"\b([a-z][a-z0-9]*(?:[.-][a-z0-9]+)+)\b")
NAME_RE = re.compile(r"^((?:Gemini|Claude|GPT|Orchestrator)\b[\w .()\-]*?)\s*$", re.I)
EFFORT_SUFFIX = re.compile(r"-(?:minimal|low|medium|high|xhigh|max)$")
MODELS_LOCK = threading.Lock()
MODELS_PENDING = False

try:
    MODEL_CACHE.update(json.loads(MODELS_FILE.read_text(encoding="utf-8")))
except (OSError, ValueError):
    pass


def parse_models(text):
    """Parse output such as `agy models`: prefer model IDs (gemini-4-neon) and fall back to display names."""
    text = ANSI_RE.sub("", text or "").replace("\r", "")
    t = text.strip()
    if t[:1] in "[{":  # JSON output
        try:
            data = json.loads(t)
            items = data if isinstance(data, list) else data.get("models") or []
            out = []
            for x in items:
                if isinstance(x, str):
                    out.append({"id": x, "label": x})
                elif isinstance(x, dict):
                    i = x.get("id") or x.get("name") or x.get("model")
                    if i:
                        out.append({"id": str(i), "label": str(x.get("display_name") or x.get("label") or x.get("title") or i)})
            return out
        except ValueError:
            pass
    models = []
    for ln in text.splitlines():
        ln = ln.strip(" \t│|*•>✓✔●○")
        if not ln or ln.lower().startswith(("available", "usage", "model ", "models", "id ", "name ")):
            continue
        m = SLUG_RE.search(ln)
        if m and "-" in m.group(1):
            rest = (ln[:m.start()] + ln[m.end():]).strip(" \t-*•:|│")
            if rest.startswith("(") and rest.endswith(")"):
                rest = rest[1:-1].strip()
            rest = re.sub(r"\s{2,}.*$", "", rest)  # drop trailing table columns (such as quota notes)
            if rest.lower().strip("()[] ") in {w.lower() for w in parse_words("default_words")}:
                rest = ""
            models.append({"id": m.group(1), "label": rest or m.group(1)})
            continue
        n = NAME_RE.match(re.split(r"\s{2,}|\t", ln)[0])
        if n:  # display name only, e.g. "Gemini 4 Neon", "Orchestrator (Neon)"
            models.append({"id": n.group(1).strip(), "label": n.group(1).strip()})
    ids = {x["id"] for x in models}
    # when a model is listed once per thinking level (gemini-4-neon-high…) and the base ID is also listed, keep only the base ID; pick the level with Effort
    models = [x for x in models if not (EFFORT_SUFFIX.search(x["id"]) and EFFORT_SUFFIX.sub("", x["id"]) in ids)]
    return list({x["id"]: x for x in models}.values())


def model_sets_effort(model, spec):
    """True when a model ID already names a reasoning level the tool knows, e.g. gemini-4-neon-high for a tool
    whose efforts include "high". `agy models` lists every model once per level and no bare ID, so the level is
    part of the model choice; sending a different --effort on top would make the run ambiguous and the stored
    effort wrong. The level in the model ID wins and no effort flag is sent."""
    m = EFFORT_SUFFIX.search(model or "")
    return bool(m and spec.get("effort_args") and m.group(0)[1:] in (spec.get("efforts") or []))


def read_models_file(path):
    """Models from a CLI's own cache of what the signed-in account may use (Codex: ~/.codex/models_cache.json).
    Entries the CLI hides from its own picker (visibility other than "list") are left out. Returns [] when the
    file is missing or unreadable, so the caller keeps the list it already has."""
    try:
        data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("models") if isinstance(data, dict) else data
    out = []
    for x in items if isinstance(items, list) else []:
        if not isinstance(x, dict) or x.get("visibility", "list") != "list":
            continue
        i = x.get("slug") or x.get("id")
        if i:
            out.append({"id": str(i), "label": str(x.get("display_name") or x.get("label") or i)})
    return out


def start_refresh_models():
    global MODELS_PENDING
    if MODELS_LOCK.locked():
        return
    MODELS_PENDING = True
    threading.Thread(target=refresh_models, daemon=True).start()


def refresh_models():
    global MODELS_PENDING
    if not MODELS_LOCK.acquire(blocking=False):
        return
    try:
        cfg = load_cfg()
        changed = False
        for name in enabled_tools(cfg):
            spec = cfg["tools"][name]
            if spec.get("models_file"):
                models = read_models_file(spec["models_file"])
                if models and MODEL_CACHE.get(name) != models:
                    print(f"[models] {name}: {len(models)} models: " + ", ".join(x["id"] for x in models), flush=True)
                    MODEL_CACHE[name], changed = models, True
                continue
            mc = spec.get("models_cmd")
            exe = mc and which(mc[0])
            if not exe:
                continue
            tmp = tempfile.mkdtemp(prefix="arena-models-")
            try:  # agy can hang without a terminal; use the pty setting, as for questions
                rc, out, err = run_streaming(exe, mc[1:], spec, tmp, 40, lambda t: None)
            except Exception as e:
                print(f"[models] {name}: {e}", flush=True)
                continue
            finally:  # the folder only gives the CLI an empty place to run in; remove it every time
                shutil.rmtree(tmp, ignore_errors=True)
            models = parse_models(out)
            if models:
                print(f"[models] {name}: {len(models)} models: " + ", ".join(x["id"] for x in models), flush=True)
                if MODEL_CACHE.get(name) != models:
                    MODEL_CACHE[name], changed = models, True
            else:  # nothing parsed: write the raw output to arena.log to help diagnose the format
                raw = ANSI_RE.sub("", out + ("\n[stderr] " + err if (err or "").strip() else "")).strip()
                print(f"[models] {name}: exit={'timeout' if rc is None else rc}, nothing parsed. Raw output:\n"
                      f"{raw[:3000] or '(empty)'}", flush=True)
        if changed:
            try:
                MODELS_FILE.write_text(json.dumps(MODEL_CACHE, ensure_ascii=False, indent=1), encoding="utf-8")
            except OSError:
                pass
    finally:
        MODELS_PENDING = False
        MODELS_LOCK.release()


# ---------------- Finding commands (PATH is short when started from Finder, so search common install locations) ----------------
def _ver_key(p):
    return [int(x) for x in re.findall(r"\d+", p)[:3]]


ARENA_HOME = Path.home() / ".ai-arena"     # one-click install location; no admin rights needed
NODE_DIR = ARENA_HOME / "node"             # standalone Node (downloaded when the system Node is < 20 or missing)
NPM_PREFIX = ARENA_HOME / "npm-global"     # CLI install folder
NODE_PIN = ARENA_HOME / "node-dir"        # folder of the chosen Node 20+; put first in PATH when running CLIs
NODE_LOCK = threading.Lock()


def search_path():
    home = str(Path.home())
    front = [str(NODE_DIR / "bin")]
    try:
        front.append(NODE_PIN.read_text().strip())
    except OSError:
        pass
    dirs = front + [str(NPM_PREFIX / "bin")] + os.environ.get("PATH", "").split(os.pathsep)
    dirs += [f"{home}/.local/bin", f"{home}/.npm-global/bin", "/opt/homebrew/bin", "/usr/local/bin",
             f"{home}/.bun/bin", f"{home}/.volta/bin", f"{home}/Library/pnpm", f"{home}/.yarn/bin",
             f"{home}/.asdf/shims", f"{home}/.local/share/mise/shims", f"{home}/.claude/local"]
    for pat in (f"{home}/.nvm/versions/node/*/bin", f"{home}/.fnm/node-versions/*/installation/bin",
                f"{home}/Library/Application Support/fnm/node-versions/*/installation/bin"):
        dirs += sorted(glob.glob(pat), key=_ver_key, reverse=True)  # newer versions first
    joined = os.pathsep.join(dict.fromkeys(d for d in dirs if d))
    npm = shutil.which("npm", path=joined)
    if npm:  # npm global install folder
        try:
            r = subprocess.run([npm, "prefix", "-g"], capture_output=True, text=True, timeout=15,
                               env={**os.environ, "PATH": joined}, stdin=subprocess.DEVNULL)
            if r.returncode == 0 and r.stdout.strip():
                joined += os.pathsep + os.path.join(r.stdout.strip(), "bin")
        except Exception:
            pass
    return os.pathsep.join(dict.fromkeys(joined.split(os.pathsep)))


PATH_CACHE = search_path()


def child_env():
    env = os.environ.copy()
    env.pop("CLAUDECODE", None)  # allow starting from inside a Claude Code terminal
    env.pop("ARENA_OPENAI_API_KEY", None)
    env.update(NO_COLOR="1", FORCE_COLOR="0", PATH=PATH_CACHE)
    return env


def which(exe):
    return shutil.which(exe, path=PATH_CACHE)


JOBS = {}  # install jobs: tool -> {"running", "ok", "log"}
HEALTH_CACHE = {}  # tool -> {"state": str, "detail": str, "checked_at": float}
HEALTH_LOCK = threading.Lock()
HEALTH_REFRESH_LOCK = threading.Lock()
HEALTH_TTL = 300

AUTH_ERR_RE = re.compile(
    r"(?i)("
    r"\bnot logged in\b|\bnot authenticated\b|\bunauthenticated\b|\bunauthorized\b|"
    r"\bplease sign in\b|\bplease log in\b|\blogin required\b|\bsign[- ]?in required\b|"
    r"\bauthentication[_ ]?(?:failed|error|required)\b|\bauth[_ ]?(?:failed|error|expired)\b|"
    r"\binvalid[_ ]?(?:api[_ ]?key|bearer|token|credentials?)\b|"
    r"\b(?:token|session|login|oauth|credential)s?\b[^\n]{0,30}\b(?:expired|invalid|revoked)\b|"
    r"\bre-?authenticate\b|\b401\b[^\n]{0,40}\b(?:unauthorized|auth|token|key)\b|"
    r"\bhttp(?:s)?\s*401\b|\bstatus(?:\s*code)?[:=\s]+401\b|"
    r"launch the cli without arguments to sign in|"
    r"run\s+[`'\"]?(?:claude|codex|agy|grok)(?:\s+auth)?\s+login\b|"
    r"please run\s+/login\b"
    r")"
)
INTERACTIVE_AUTH_PROMPT_RE = re.compile(
    r"(?i)("
    r"authentication required\.\s*please visit the url to log in|"
    r"waiting for authentication\s*\(timeout|"
    r"paste the authorization code here and press enter|"
    r"please visit the following url to authorize"
    r")"
)
OFFLINE_ERR_RE = re.compile(
    r"(?i)("
    r"\beconnrefused\b|\beconnreset\b|\betimedout\b|\benotfound\b|\beai_again\b|"
    r"\behostunreach\b|\benetunreach\b|\berr_network\b|\beconnaborted\b|"
    r"\bfetch failed\b|\bfailed to fetch\b|\bnetwork\s+error\b|\bno internet\b|"
    r"\bconnection\s+(?:refused|reset|closed|aborted|timed\s*out|failed|lost|dropped)\b|"
    r"\bcould not resolve host\b|\bgetaddrinfo\b|\bdns\s+(?:lookup\s+)?failed\b|"
    r"\bsocket hang up\b|\btls\s+handshake\b|\bssl\s+(?:error|handshake)\b|"
    r"\bunable to connect\b|\bcannot connect\b|\bserver disconnected\b|"
    r"\bunexpected eof\b|\bupstream connect error\b|\bservice unavailable\b|"
    r"\b(?:502|503|504)\s+(?:bad gateway|service unavailable|gateway timeout)\b|"
    r"\bnetwork is unreachable\b|\bconnecttimeout\b"
    r")"
)


def _short_detail(text, limit=120):
    cleaned = ANSI_RE.sub("", text or "").replace("\r", "\n")
    for raw in cleaned.splitlines():
        line = raw.strip()
        if not line or line.startswith("WARNING:") or line.startswith("[auth]") or line.startswith("[chat") or line.startswith("[resume]"):
            continue
        if re.fullmatch(r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏\s]+.*", line) and "Fetching" in line:
            continue
        return line[:limit]
    return ""


def classify_failure(log_text, out_text="", had_error=False):
    """Classify a CLI failure into 'auth_required', 'offline', 'error', or ''."""
    log_clean = ANSI_RE.sub("", log_text or "")
    out_clean = ANSI_RE.sub("", out_text or "").strip()
    sample = log_clean + ("\n" + out_clean if out_clean and len(out_clean) < 1200 else "")
    if AUTH_ERR_RE.search(sample):
        return "auth_required"
    if OFFLINE_ERR_RE.search(sample):
        return "offline"
    if had_error:
        return "error"
    return ""


def record_health(name, state, detail=""):
    with HEALTH_LOCK:
        prev = HEALTH_CACHE.get(name) or {}
        if state == "ready" and not detail and prev.get("state") == "ready":
            detail = prev.get("detail", "")
        HEALTH_CACHE[name] = {"state": state, "detail": detail, "checked_at": time.time()}


def _record_run_health(name, status, log_text="", out_text=""):
    if status == "ok":
        record_health(name, "ready")
    elif status == "auth_required":
        record_health(name, "auth_required", _short_detail(log_text or out_text))
    elif status == "offline":
        record_health(name, "offline", _short_detail(log_text or out_text))
    elif status == "idle_timeout":
        record_health(name, "timeout", _short_detail(log_text))
    elif status == "not_installed":
        record_health(name, "missing", _short_detail(log_text))


def _iso_expired(value):
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt <= datetime.now(timezone.utc)
    except ValueError:
        return False


def _antigravity_use_arena_dir(spec):
    """True when AI Arena runs `agy` against ~/.gemini/antigravity-arena (desktop sync enabled)."""
    if not (spec and spec.get("continue_antigravity")):
        return False
    try:
        return bool(get_setting("antigravity_desktop_sync", False))
    except Exception:
        return False


def _login_command(tool, spec):
    cmd = (spec.get("login") or "").strip()
    if not cmd:
        return ""
    if tool == "antigravity" and _antigravity_use_arena_dir(spec) and "--app_data_dir" not in cmd:
        return f"{cmd} --app_data_dir={ANTIGRAVITY_ARENA_APP_DIR}"
    return cmd


def check_tool_health(name, spec, path, lang="en"):
    """Actively probe whether a tool is signed in / reachable. Returns (state, detail)."""
    if spec.get("transport") == "openai_responses":
        return ("ready", "Responses API") if openai_ready() else ("auth_required", M(lang, "health_api_key"))
    if not path:
        return "missing", M(lang, "health_missing", exe=spec["cmd"][0])
    kind = spec.get("auth_check") or ""
    if not kind:
        return "unknown", ""
    env = child_env()
    for k in spec.get("strip_env") or []:
        env.pop(k, None)
    try:
        if kind == "claude":
            r = subprocess.run([path, "auth", "status"], capture_output=True, text=True, timeout=15,
                               env=env, stdin=subprocess.DEVNULL)
            raw = ANSI_RE.sub("", r.stdout or "").strip()
            obj = None
            try:
                i, j = raw.find("{"), raw.rfind("}")
                if i >= 0 and j > i:
                    obj = json.loads(raw[i:j + 1])
            except ValueError:
                obj = None
            if isinstance(obj, dict) and "loggedIn" in obj:
                if obj.get("loggedIn"):
                    if _iso_expired(obj.get("loginExpiresAt")):
                        return "auth_required", M(lang, "health_expired")
                    parts = [str(obj.get(k) or "").strip() for k in ("authMethod", "email")]
                    return "ready", " · ".join(x for x in parts if x)[:100]
                return "auth_required", M(lang, "health_not_logged_in")
            combined = (r.stdout or "") + "\n" + (r.stderr or "")
            cls = classify_failure(combined)
            if cls:
                fallback = M(lang, "health_not_logged_in" if cls == "auth_required" else "health_offline")
                return cls, _short_detail(combined) or fallback
            return ("ready", _short_detail(combined)) if r.returncode == 0 else ("offline", _short_detail(combined) or M(lang, "health_offline"))
        if kind == "codex":
            r = subprocess.run([path, "login", "status"], capture_output=True, text=True, timeout=15,
                               env=env, stdin=subprocess.DEVNULL)
            combined = ANSI_RE.sub("", (r.stdout or "") + "\n" + (r.stderr or ""))
            low = combined.lower()
            if "not logged in" in low:
                return "auth_required", M(lang, "health_not_logged_in")
            if r.returncode == 0 and "logged in" in low:
                line = next((ln.strip() for ln in combined.splitlines() if "logged in" in ln.lower()), "")
                return "ready", line[:100]
            cls = classify_failure(combined)
            if cls:
                fallback = M(lang, "health_not_logged_in" if cls == "auth_required" else "health_offline")
                return cls, _short_detail(combined) or fallback
            return ("ready", _short_detail(combined)) if r.returncode == 0 else ("auth_required", _short_detail(combined) or M(lang, "health_not_logged_in"))
        if kind == "antigravity":
            args = ["models"]
            if _antigravity_use_arena_dir(spec):
                args = [f"--app_data_dir={ANTIGRAVITY_ARENA_APP_DIR}", *args]
            tmp = tempfile.mkdtemp(prefix="arena-health-")
            try:
                rc, out, err = run_streaming(path, args, spec, tmp, 20, lambda t: None,
                                             stop_on_auth_prompt=True)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            models = parse_models(out)
            if rc == 0 and models:
                if not MODEL_CACHE.get(name):
                    MODEL_CACHE[name] = models
                return "ready", M(lang, "health_models_ok", n=len(models))
            combined = ANSI_RE.sub("", (out or "") + "\n" + (err or ""))
            cls = classify_failure(combined)
            if cls == "auth_required":
                return "auth_required", M(lang, "health_not_logged_in")
            if rc is None:
                return "timeout", M(lang, "detect_timeout")
            if cls == "offline":
                return "offline", _short_detail(combined) or M(lang, "health_offline")
            if rc == 0:
                return "ready", ""
            return "offline", _short_detail(combined) or M(lang, "health_offline")
        if kind == "grok":
            r = subprocess.run([path, "--no-auto-update", "models"], capture_output=True, text=True, timeout=15,
                               env=env, stdin=subprocess.DEVNULL)
            combined = ANSI_RE.sub("", (r.stdout or "") + "\n" + (r.stderr or ""))
            low = combined.lower()
            if "not authenticated" in low or "not logged in" in low or "please sign in" in low:
                return "auth_required", M(lang, "health_not_logged_in")
            if r.returncode == 0 and ("logged in" in low or "available models" in low):
                line = next((ln.strip() for ln in combined.splitlines() if "logged in" in ln.lower()), "")
                return "ready", line[:100]
            cls = classify_failure(combined)
            if cls:
                fallback = M(lang, "health_not_logged_in" if cls == "auth_required" else "health_offline")
                return cls, _short_detail(combined) or fallback
            return ("ready", _short_detail(combined)) if r.returncode == 0 else ("offline", _short_detail(combined) or M(lang, "health_offline"))
    except subprocess.TimeoutExpired:
        return "timeout", M(lang, "detect_timeout")
    except Exception as e:
        return "offline", str(e)[:120]
    return "unknown", ""


def check_all_health(lang="en", force=False):
    """Return cached or freshly probed connection/auth status for all enabled tools and the judge."""
    cfg = load_cfg()
    jn = judge_tool(cfg)
    names = enabled_tools(cfg) + ([jn] if jn and jn not in enabled_tools(cfg) else [])
    now = time.time()
    if not force:
        with HEALTH_LOCK:
            if names and all(n in HEALTH_CACHE and now - HEALTH_CACHE[n]["checked_at"] < HEALTH_TTL for n in names):
                return {n: dict(HEALTH_CACHE[n]) for n in names}
    with HEALTH_REFRESH_LOCK:
        now = time.time()
        if not force:
            with HEALTH_LOCK:
                if names and all(n in HEALTH_CACHE and now - HEALTH_CACHE[n]["checked_at"] < HEALTH_TTL for n in names):
                    return {n: dict(HEALTH_CACHE[n]) for n in names}
        def probe(name, spec):
            path = None if spec.get("transport") == "openai_responses" else which(spec["cmd"][0])
            state, detail = check_tool_health(name, spec, path, lang)
            record_health(name, state, detail)

        ths = [threading.Thread(target=probe, args=(n, cfg["tools"][n]), daemon=True) for n in names]
        for th in ths:
            th.start()
        for th in ths:
            th.join(25)
    with HEALTH_LOCK:
        return {n: dict(HEALTH_CACHE[n]) for n in names if n in HEALTH_CACHE}


def start_refresh_health(lang="en"):
    threading.Thread(target=check_all_health, args=(lang, True), daemon=True).start()


def doctor(lang="en"):
    global PATH_CACHE
    PATH_CACHE = search_path()
    cfg, res = load_cfg(), {}

    def check(name, spec):
        exe = spec["cmd"][0]
        if spec.get("transport") == "openai_responses":
            conn, conn_detail = check_tool_health(name, spec, None, lang)
            record_health(name, conn, conn_detail)
            res[name] = {"name": name, "api": True, "ready": openai_ready(), "path": "api.openai.com",
                         "version": "Responses API", "conn": conn, "conn_detail": conn_detail}
            return
        path, ver = which(exe), ""
        if path:
            try:
                r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20,
                                   env=child_env(), stdin=subprocess.DEVNULL)
                lines = (r.stdout.strip() or r.stderr.strip()).splitlines()
                ver = lines[0][:80] if lines else ""
            except Exception:
                ver = M(lang, "detect_timeout")
        conn, conn_detail = check_tool_health(name, spec, path, lang)
        record_health(name, conn, conn_detail)
        res[name] = {"name": name, "exe": exe, "path": path, "version": ver, "role": spec.get("role", ""),
                     "install": bool(spec.get("package") or spec.get("install_script")),
                     "login": _login_command(name, spec), "hint": tool_text(lang, name, spec, "hint"),
                     "conn": conn, "conn_detail": conn_detail}

    jn = judge_tool(cfg)
    names = enabled_tools(cfg) + ([jn] if jn and jn not in enabled_tools(cfg) else [])
    ths = [threading.Thread(target=check, args=(n, cfg["tools"][n])) for n in names]
    for th in ths:
        th.start()
    for th in ths:
        th.join(30)
    node = ""
    if which("node"):
        try:
            node = subprocess.run([which("node"), "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            pass
    start_refresh_models()
    return {"tools": [res[n] for n in cfg["tools"] if n in res], "npm": which("npm"), "node": node,
            "path": PATH_CACHE, "jobs": JOBS}


def node_version(node):
    try:
        v = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
        return int(v.lstrip("v").split(".")[0]), v
    except Exception:
        return 0, ""


def ensure_node(log, lang="en"):
    """Return the npm to use: a downloaded standalone Node first, the system Node if it is >= 20, otherwise download Node 22."""
    if (NODE_DIR / "bin" / "npm").exists():
        return str(NODE_DIR / "bin" / "npm")
    first_old = ""
    for d in search_path().split(os.pathsep):  # first Node 20+ in PATH order (for example one installed by nvm)
        node, npm = os.path.join(d, "node"), os.path.join(d, "npm")
        if d == str(NODE_DIR / "bin") or not (os.access(node, os.X_OK) and os.path.exists(npm)):
            continue
        major, ver = node_version(node)
        if major >= 20:
            ARENA_HOME.mkdir(exist_ok=True)
            NODE_PIN.write_text(d)
            log(M(lang, "node_use", ver=ver, d=d))
            return npm
        first_old = first_old or ver
    log(M(lang, "node_none", old=M(lang, "node_old_is", v=first_old) if first_old else M(lang, "node_old_none"), dir=NODE_DIR))
    with NODE_LOCK:
        if (NODE_DIR / "bin" / "npm").exists():
            return str(NODE_DIR / "bin" / "npm")
        plat = {"darwin": "darwin", "linux": "linux"}.get(sys.platform)
        if not plat:
            raise RuntimeError(M(lang, "node_unsupported"))
        arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
        r = subprocess.run(["curl", "-fsSL", "https://nodejs.org/dist/index.json"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode:
            raise RuntimeError(M(lang, "node_index_fail", e=r.stderr.strip()))
        ver = next(e["version"] for e in json.loads(r.stdout) if e["version"].startswith("v22."))
        name = f"node-{ver}-{plat}-{arch}"
        url = f"https://nodejs.org/dist/{ver}/{name}.tar.gz"
        ARENA_HOME.mkdir(exist_ok=True)
        tgz = ARENA_HOME / "node.tar.gz"
        log(M(lang, "node_dl", url=url))
        r = subprocess.run(["curl", "-fL", "--silent", "--show-error", "-o", str(tgz), url],
                           capture_output=True, text=True, timeout=1200)
        if r.returncode:
            raise RuntimeError(M(lang, "node_dl_fail", e=r.stderr.strip()))
        subprocess.run(["tar", "xzf", str(tgz), "-C", str(ARENA_HOME)], check=True, timeout=300)
        if NODE_DIR.exists():
            shutil.rmtree(NODE_DIR)
        (ARENA_HOME / name).rename(NODE_DIR)
        tgz.unlink()
        log(M(lang, "node_ready", ver=ver))
    return str(NODE_DIR / "bin" / "npm")


def start_install(tool, lang="en"):
    spec = load_cfg()["tools"].get(tool) or {}
    pkg, script = spec.get("package"), spec.get("install_script")
    if not pkg and not script:
        return M(lang, "no_install")
    if JOBS.get(tool, {}).get("running"):
        return M(lang, "installing")
    job = JOBS[tool] = {"running": True, "ok": None, "log": ""}

    def log(t):
        job["log"] += t

    def work():
        global PATH_CACHE
        try:
            if script:  # official install script (e.g. Antigravity CLI, installs to ~/.local/bin)
                log(f"$ {script}\n")
                p = subprocess.Popen(["/bin/bash", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, env=child_env(), stdin=subprocess.DEVNULL, bufsize=1)
                for line in p.stdout:
                    log(ANSI_RE.sub("", line))
                p.wait()
                job["ok"] = p.returncode == 0
                raise StopIteration
            npm = ensure_node(log, lang)
            PATH_CACHE = search_path()
            log(f"$ npm install -g --prefix ~/.ai-arena/npm-global {pkg}\n")
            env = child_env()
            env["PATH"] = str(Path(npm).parent) + os.pathsep + PATH_CACHE  # make npm use the matching node
            p = subprocess.Popen([npm, "install", "-g", "--prefix", str(NPM_PREFIX), pkg],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 env=env, stdin=subprocess.DEVNULL, bufsize=1)
            for line in p.stdout:
                log(line)
            p.wait()
            job["ok"] = p.returncode == 0
        except StopIteration:
            pass
        except Exception as e:
            log(f"\n❌ {e}\n")
            job["ok"] = False
        PATH_CACHE = search_path()
        log(M(lang, "install_ok") if job["ok"] else M(lang, "install_fail"))
        job["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return ""


def open_login(tool, lang="en"):
    spec = load_cfg()["tools"].get(tool) or {}
    cmd = _login_command(tool, spec)
    if not cmd:
        return M(lang, "no_login")
    if sys.platform != "darwin":
        return M(lang, "login_manual", cmd=cmd)
    script = Path(tempfile.gettempdir()) / f"arena-login-{tool}.command"
    hint = tool_text(lang, tool, spec, "hint")
    title, done = M(lang, "login_title", tool=tool, hint=hint), M(lang, "login_done")
    script.write_text(f"#!/bin/bash\nexport PATH={shlex.quote(PATH_CACHE)}\necho {shlex.quote(title)}\n"
                      f"echo\n{cmd}\necho\necho {shlex.quote(done)}\n", encoding="utf-8")
    script.chmod(0o755)
    subprocess.Popen(["/usr/bin/open", str(script)])  # .command files open in Terminal; no extra permission needed
    return ""


# ---------------- Workspace and continuing a session in the tool's own app ----------------
def workspace_dir(cfg=None):
    """Folder the tools run in when no working folder is set (config "workspace", default ~/AI Arena).
    Its name is also the group name the sessions get in the Claude Desktop sidebar."""
    cfg = cfg or load_cfg()
    d = Path(os.environ.get("ARENA_WORKSPACE") or cfg.get("workspace") or DEFAULT_CFG["workspace"]).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def legacy_workdir(run):
    """Folder an older round ran in, before the folder was recorded: the working folder,
    else the round's attachments folder, else the folder the server was started from."""
    if run.get("workdir"):
        return run["workdir"]
    if run.get("cwd"):
        return run["cwd"]
    if json.loads(run.get("attachments") or "[]"):
        return str(ATTACH_DIR / run["id"])
    return os.getcwd()


def session_for(rid, tool):
    """(session ID, folder) of a tool's conversation as of this round."""
    run = q("SELECT * FROM runs WHERE id=?", (rid,), one=True)
    if not run:
        return "", ""
    thread = run.get("thread") or run["id"]
    rows = q("""SELECT o.session FROM runs r JOIN outputs o ON o.run_id=r.id AND o.tool=?
                WHERE (r.id=? OR r.thread=?) AND r.created_at<=? AND o.session<>'' AND o.status='ok'
                ORDER BY r.created_at""", (tool, thread, thread, run["created_at"]))
    root = q("SELECT * FROM runs WHERE id=?", (thread,), one=True) or run
    return (rows[-1]["session"] if rows else ""), legacy_workdir(run if run.get("workdir") else root)


def get_setting(key, default=None):
    r = q("SELECT v FROM settings WHERE k=?", (key,), one=True)
    return json.loads(r["v"]) if r else default


def set_setting(key, value):
    q("INSERT OR REPLACE INTO settings(k, v) VALUES(?, ?)", (key, json.dumps(value)))


SYNC_LOCK = threading.Lock()
CODEX_DESKTOP_LOCK = threading.Lock()
ANTIGRAVITY_DESKTOP_LOCK = threading.Lock()
ANTIGRAVITY_PROJECT_LOCK = threading.Lock()  # separate from the lock above: a sync holds that one while it looks up the project
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")


def _pbtxt_quote(text):
    clean = re.sub(r"[\r\n\t]+", " ", (text or "").strip())
    return clean.replace("\\", "\\\\").replace('"', '\\"')


ANTIGRAVITY_ARENA_APP_DIR = "antigravity-arena"


def _antigravity_dirs():
    gemini = Path.home() / ".gemini"
    return gemini / "antigravity-cli", gemini / "antigravity", gemini / "config" / "projects"


def _antigravity_source_dir(sid=""):
    """Where AI Arena's agy CLI stores `sid`. New synced sessions use ~/.gemini/antigravity-arena so
    interactive `agy` terminals in ~/.gemini/antigravity-cli cannot race on SQLite schema init."""
    gemini = Path.home() / ".gemini"
    arena_root = gemini / ANTIGRAVITY_ARENA_APP_DIR
    cli_root = gemini / "antigravity-cli"
    if sid:
        for root in (arena_root, cli_root):
            conv = root / "conversations"
            if (conv / f"{sid}.db").is_file() or (conv / f"{sid}.pb").is_file():
                return root
    return arena_root


def _antigravity_db_valid(path):
    """True when `path` is a readable Antigravity SQLite trajectory with populated metadata."""
    if not Path(path).is_file():
        return False
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(path), uri=True, timeout=5)
        try:
            row = conn.execute("SELECT trajectory_type FROM trajectory_meta LIMIT 1").fetchone()
            blob = conn.execute("SELECT length(data) FROM trajectory_metadata_blob WHERE id='main' LIMIT 1").fetchone()
            return bool(row and row[0] and blob and blob[0])
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _antigravity_live_hubs():
    """Return live Antigravity Desktop Hub endpoints [(http_port, csrf_token)] from ~/.gemini/antigravity/daemon."""
    _, desk_root, _ = _antigravity_dirs()
    daemon_dir = desk_root / "daemon"
    if not daemon_dir.is_dir():
        return []
    hubs = []
    for p in sorted(daemon_dir.glob("hub_*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            pid = int(data.get("pid") or 0)
            port = int(data.get("httpPort") or 0)
            tok = str(data.get("csrfToken") or "")
            if not (pid > 0 and port > 0 and tok):
                continue
            os.kill(pid, 0)  # raises ProcessLookupError if stale
            hubs.append((port, tok, str(data.get("lsVersion") or "")))
        except (OSError, ValueError):
            continue
    hubs.sort(key=lambda h: tuple(int(x) for x in re.findall(r"\d+", h[2])) or (0,), reverse=True)
    return [(port, tok) for port, tok, _ in hubs]


def _antigravity_hub_sync_live(sid, title=""):
    """Notify the running Antigravity Desktop ConversationService so the synced conversation appears
    and refreshes immediately in the live sidebar. Preserves any user-edited title already set in Desktop."""
    if not UUID_RE.fullmatch(sid or ""):
        return False
    import urllib.request
    import urllib.error
    for port, tok in _antigravity_live_hubs():
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": tok,
        }
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/product.v1.ConversationService/GetConversation",
                data=json.dumps({"conversationId": sid}).encode("utf-8"),
                headers=headers,
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                conv = json.loads(resp.read().decode("utf-8"))
            existing_title = ((conv.get("annotations") or {}).get("title") or "").strip()
            final_title = existing_title or (title or "").strip()
            ann = {"title": final_title} if final_title else {}
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/product.v1.ConversationService/UpdateConversation",
                data=json.dumps({"conversationId": sid, "annotations": ann}).encode("utf-8"),
                headers=headers,
            )
            with urllib.request.urlopen(req2, timeout=3):
                return True
        except (OSError, ValueError, urllib.error.URLError):
            continue
    return False


def _project_folder_uris(data):
    """folderUri strings of an Antigravity project file. The files belong to Antigravity, so every level is
    type-checked: an unexpected shape yields nothing instead of raising."""
    if not isinstance(data, dict):
        return []
    block = data.get("projectResources")
    items = block.get("resources") if isinstance(block, dict) else None
    out = []
    for res in items if isinstance(items, list) else []:
        if not isinstance(res, dict):
            continue
        git = res.get("gitFolder")
        fu = res.get("folderUri") or (git.get("folderUri") if isinstance(git, dict) else "")
        if isinstance(fu, str) and fu:
            out.append(fu)
    return out


def _find_or_create_antigravity_project(folder):
    resolved = Path(folder).expanduser().resolve()
    target_uri = "file://" + urllib.parse.quote(str(resolved), safe="/")
    _, _, proj_dir = _antigravity_dirs()
    proj_dir.mkdir(parents=True, exist_ok=True)
    for p in sorted(proj_dir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        pid = str(data.get("id") or "").strip()
        if not pid or pid == "default-cli-project":
            continue
        for fu in _project_folder_uris(data):
            if fu == target_uri or (fu.startswith("file://") and urllib.parse.unquote(fu[7:]).rstrip("/") == str(resolved).rstrip("/")):
                return pid, str(data.get("name") or resolved.name or "AI Arena")
    pid = str(uuid.uuid4())
    name = resolved.name or "AI Arena"
    payload = {
        "id": pid,
        "name": name,
        "projectResources": {"resources": [{"folderUri": target_uri}]},
        "permissionGrants": {"v2Migrated": True},
        "settings": {},
        "isWorkspaceOnly": False,
    }
    tmp = proj_dir / f".{pid}.json.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, proj_dir / f"{pid}.json")
    return pid, name


def ensure_antigravity_project(folder):
    """Find or create an Antigravity project in ~/.gemini/config/projects for `folder`.
    Returns (project_id, project_name) or ("", ""). Never raises: it runs on the way to starting a tool,
    where an exception would leave the round unfinished. The lock makes find-or-create one step, so two
    rounds starting together in a new folder do not each create a project for it."""
    if not folder:
        return "", ""
    try:
        with ANTIGRAVITY_PROJECT_LOCK:
            return _find_or_create_antigravity_project(folder)
    except Exception as exc:
        print(f"[Antigravity] project lookup failed for {folder}: {exc}", flush=True)
        return "", ""


def _write_antigravity_title(root_dir, sid, title):
    """Give a conversation a title if it has none. An annotation file that already exists keeps all of its
    other fields (such as last_user_view_time): the title is added in front, nothing is replaced."""
    if not title:
        return
    ann_dir = root_dir / "annotations"
    ann_path = ann_dir / f"{sid}.pbtxt"
    try:
        existing = ann_path.read_bytes() if ann_path.exists() else b""
        if re.search(r'(^|\s)title\s*:', existing.decode("utf-8", "ignore")):
            return
        ann_dir.mkdir(parents=True, exist_ok=True)
        tmp = ann_dir / f".{sid}.pbtxt.tmp"
        line = f'title:"{_pbtxt_quote(title)}"'.encode("utf-8")
        tmp.write_bytes(line + (b" " + existing.lstrip() if existing.strip() else b"\n"))
        os.chmod(tmp, 0o600)
        os.replace(tmp, ann_path)
    except OSError:
        pass


def _copy_atomic(src, dst, mode=0o600):
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}"
    try:
        shutil.copy2(src, tmp)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _sqlite_ro_uri(path):
    return "file:" + urllib.parse.quote(str(path)) + "?mode=ro"


def _db_fingerprint(path):
    """Row count, highest rowid and a content hash of every table in a conversation database, as one string
    ("table:rows:max_rowid:hash|..."). "" for a missing file or one with no tables; None when the file cannot
    be read as a database. Two copies with the same fingerprint hold the same conversation. The hash matters:
    one new turn on each side gives equal row counts, and only the content tells the two copies apart."""
    if not Path(path).is_file():
        return ""
    import hashlib
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(path), uri=True, timeout=10)
        conn.text_factory = bytes  # hash the stored bytes; never fail on text that is not valid UTF-8
        try:
            parts = []
            for (raw,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                       "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall():
                name = raw.decode("utf-8", "replace")
                ident = '"' + name.replace('"', '""') + '"'
                try:
                    top = conn.execute(f"SELECT coalesce(max(rowid), 0) FROM {ident}").fetchone()[0]
                except sqlite3.OperationalError:  # a WITHOUT ROWID table
                    top = ""
                cnt, digest = 0, hashlib.sha256()
                for row in conn.execute(f"SELECT * FROM {ident}"):
                    cnt += 1
                    digest.update(repr(row).encode("utf-8"))
                parts.append(f"{name}:{cnt}:{top}:{digest.hexdigest()[:16]}")
            return "|".join(parts)
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _antigravity_db_action(sid, src_db, dst_db):
    """What to do with the desktop copy of a conversation database: "copy", "same" or "conflict".
    The copy only ever goes CLI -> desktop, so it must not run over turns that were added in the desktop app.
    The desktop copy may be overwritten when it is missing or empty, or when it still looks exactly as Arena
    left it at the last sync; if it changed since then, or cannot be read, that is a conflict.
    A copy Arena has no record of (made before this check existed) is overwritten only while it is not
    ahead of the CLI copy in any table; the first sync then records it and the exact check applies from there."""
    dst_fp = _db_fingerprint(dst_db)
    if dst_fp == "":
        return "copy"
    if dst_fp is None:
        return "conflict"
    src_fp = _db_fingerprint(src_db)
    if dst_fp == src_fp:
        return "same"
    last = (get_setting("antigravity_sync_state", {}) or {}).get(sid)
    if last is not None:
        return "copy" if last == dst_fp else "conflict"
    return "copy" if _fingerprint_not_ahead(dst_fp, src_fp) else "conflict"


def _fingerprint_not_ahead(fp, other):
    """True when no table in fingerprint `fp` has more rows, or a higher rowid, than in `other`."""
    def parse(text):
        out = {}
        for part in (text or "").split("|"):
            fields = part.rsplit(":", 3)  # table:rows:max_rowid:hash; the hash plays no part in "ahead"
            if len(fields) == 4 and fields[0]:
                out[fields[0]] = (int(fields[1] or 0), int(fields[2] or 0))
        return out

    try:
        mine, theirs = parse(fp), parse(other)
    except ValueError:
        return False
    return bool(theirs) and all(n in theirs and c <= theirs[n][0] and t <= theirs[n][1] for n, (c, t) in mine.items())


def _remember_antigravity_sync(sid, fingerprint):
    if not fingerprint:
        return
    state = get_setting("antigravity_sync_state", {}) or {}
    state.pop(sid, None)  # re-insert so the newest entries are last
    state[sid] = fingerprint
    set_setting("antigravity_sync_state", dict(list(state.items())[-2000:]))


def _sqlite_backup_into(src_db, dst_db, wait=20):
    """Copy the source database into the destination through SQLite's backup API, writing to the destination
    file in place. Antigravity Desktop keeps its conversation databases open in WAL mode; swapping the file
    underneath it (os.replace) would leave its -wal/-shm files paired with a different database, which
    corrupts the conversation. Going through SQLite takes the proper locks, commits the copy as one
    transaction that other connections see, and lets SQLite deal with any leftover -wal file.
    Raises sqlite3.Error if the destination stays locked for longer than `wait` seconds."""
    deadline = time.time() + wait

    def progress(status, remaining, total):  # called after every step, including the ones that found it locked
        if status in (5, 6) and time.time() > deadline:  # SQLITE_BUSY, SQLITE_LOCKED
            raise sqlite3.OperationalError("the desktop copy is locked by another program")

    src = sqlite3.connect(_sqlite_ro_uri(src_db), uri=True, timeout=10)
    try:
        dst = sqlite3.connect(str(dst_db), timeout=max(0.1, min(5, wait)))
        try:
            src.backup(dst, progress=progress)
        finally:
            dst.close()
    finally:
        src.close()
    os.chmod(dst_db, 0o600)


def sync_antigravity_session(sid, folder="", title="", open_app=False, lang="en"):
    """Copy a CLI Antigravity conversation (db/pb/brain/annotation) into ~/.gemini/antigravity
    so Antigravity Desktop can display and continue the full Q&A.
    Returns (ok, info, project_id, conflict). conflict is True when the desktop copy has changes of its own
    and was left untouched; with open_app the app is still opened in that case."""
    if not UUID_RE.fullmatch(sid or ""):
        return False, "invalid session id", "", False
    _, desk_root, _ = _antigravity_dirs()
    cli_root = _antigravity_source_dir(sid)
    src_db = cli_root / "conversations" / f"{sid}.db"
    src_pb = cli_root / "conversations" / f"{sid}.pb"
    dst_conv = desk_root / "conversations"
    dst_db = dst_conv / f"{sid}.db"
    dst_pb = dst_conv / f"{sid}.pb"
    if not src_db.is_file() and not src_pb.is_file() and not dst_db.is_file():
        return False, "conversation store not found", "", False
    pid, pname = ensure_antigravity_project(folder)
    conflict = False
    try:
        dst_conv.mkdir(parents=True, exist_ok=True)
        if src_db.is_file() and _antigravity_db_valid(src_db):
            action = _antigravity_db_action(sid, src_db, dst_db)
            conflict = action == "conflict"
            if action == "copy":
                _sqlite_backup_into(src_db, dst_db)
            if action in ("copy", "same"):  # remember what the desktop copy looked like when Arena last matched it
                _remember_antigravity_sync(sid, _db_fingerprint(dst_db))
        if conflict:  # the desktop side has turns of its own: leave every file of that conversation alone
            print(f"[Antigravity] {sid}: desktop copy changed since the last sync; not overwritten", flush=True)
            if not open_app:
                return False, M(lang, "antigravity_desktop_conflict"), pname, True
        if src_pb.is_file() and not conflict:
            _copy_atomic(src_pb, dst_pb, mode=0o600)
        src_brain = cli_root / "brain" / sid
        if src_brain.is_dir() and not conflict:
            dst_brain = desk_root / "brain" / sid
            for root, _, files in os.walk(src_brain):
                rel = Path(root).relative_to(src_brain)
                for fn in files:
                    sp = Path(root) / fn
                    if not sp.is_file() or sp.is_symlink():
                        continue
                    dp = dst_brain / rel / fn
                    try:
                        if dp.is_file() and dp.stat().st_size == sp.stat().st_size and dp.stat().st_mtime >= sp.stat().st_mtime:
                            continue
                        _copy_atomic(sp, dp, mode=None)
                    except OSError:
                        pass
        if title:
            _write_antigravity_title(cli_root, sid, title)
        live_ok = _antigravity_hub_sync_live(sid, title)
        if not live_ok:
            time.sleep(0.3)
            live_ok = _antigravity_hub_sync_live(sid, title)
        if title and not live_ok:
            _write_antigravity_title(desk_root, sid, title)
    except (OSError, sqlite3.Error) as exc:
        return False, str(exc), pname, False
    if open_app and sys.platform == "darwin":
        url = f"antigravity://open?project={urllib.parse.quote(pid)}" if pid else "antigravity://open"
        try:
            r = subprocess.run(["/usr/bin/open", "-b", "com.google.antigravity", url], capture_output=True, text=True, timeout=15)
            if r.returncode:
                r2 = subprocess.run(["/usr/bin/open", "-a", "Antigravity"], capture_output=True, text=True, timeout=15)
                if r2.returncode:
                    return False, (r.stderr or r2.stderr or r.stdout or r2.stdout).strip()[-300:], pname, conflict
        except (OSError, subprocess.TimeoutExpired) as exc:  # the files are already in place; only opening the app failed
            return False, str(exc), pname, conflict
    return True, pname or Path(folder).name or "AI Arena", pid, conflict


def _root_prompt_title(rid):
    run = q("SELECT id, thread, prompt FROM runs WHERE id=?", (rid,), one=True)
    if not run:
        return ""
    root_id = run.get("thread") or run["id"]
    root = q("SELECT prompt FROM runs WHERE id=?", (root_id,), one=True) or run
    first = re.sub(r"\s+", " ", (root.get("prompt") or "").strip().split("\n")[0])
    return first if len(first) <= 40 else first[:40].rstrip() + "…"


def desktop_sync(rid, lang="en", tool=None):
    """Apply each desktop preference for completed native sessions."""
    claude_sync = bool(get_setting("desktop_sync", False))
    codex_open = sys.platform == "darwin" and bool(get_setting("codex_desktop_open", False))
    ag_sync = bool(get_setting("antigravity_desktop_sync", False))
    if not (claude_sync or codex_open or ag_sync):
        return
    tools = load_cfg()["tools"]
    for o in q("SELECT tool, status, session, length(trim(coalesce(output, ''))) > 0 AS has_output "
               "FROM outputs WHERE run_id=?", (rid,)):
        if tool and o["tool"] != tool:
            continue
        spec = tools.get(o["tool"]) or {}
        is_codex = o["tool"] == "codex" and bool(spec.get("continue_url"))
        is_ag = o["tool"] == "antigravity" and bool(spec.get("continue_antigravity"))
        if o["status"] != "ok" or not o["session"]:
            continue
        if is_ag:
            if not (ag_sync and o["has_output"] and UUID_RE.fullmatch(o["session"])):
                continue
            _, folder = session_for(rid, o["tool"])
            title = _root_prompt_title(rid)
            with ANTIGRAVITY_DESKTOP_LOCK:
                ok, info, _, _ = sync_antigravity_session(o["session"], folder=folder, title=title, open_app=False, lang=lang)
            note = M(lang, "antigravity_desktop_synced" if ok else "antigravity_desktop_sync_failed",
                     app=spec.get("continue_app") or "Antigravity", folder=info, msg=info)
            q("UPDATE outputs SET log=COALESCE(log,'')||? WHERE run_id=? AND tool=?", (note, rid, o["tool"]))
            print(note.strip(), flush=True)
            continue
        if is_codex:
            if not (codex_open and o["has_output"] and UUID_RE.fullmatch(o["session"])):
                continue
            lock, setting = CODEX_DESKTOP_LOCK, "codex_desktop_opened"
        elif claude_sync and spec.get("continue_desktop"):
            lock, setting = SYNC_LOCK, "desktop_synced"
        else:
            continue
        with lock:  # each session only once
            done = get_setting(setting, [])
            if o["session"] in done:
                continue
            try:
                ok, message, _ = continue_session(rid, o["tool"], "app", lang, background=is_codex)
            except (OSError, subprocess.TimeoutExpired) as exc:
                ok, message = False, str(exc)
            if ok:
                set_setting(setting, (done + [o["session"]])[-5000:])
        ok_key, fail_key = ("codex_desktop_opened", "codex_desktop_open_failed") if is_codex else (
            "desktop_synced", "desktop_sync_fail")
        note = M(lang, ok_key if ok else fail_key, app=spec.get("continue_app") or o["tool"], msg=message)
        q("UPDATE outputs SET log=COALESCE(log,'')||? WHERE run_id=? AND tool=?", (note, rid, o["tool"]))
        print(note.strip(), flush=True)


def session_title(spec, question, lang="en"):
    """Title for a new session. With "Add new conversations to Claude Desktop" on, a quick model call sums up the
    question (title_cmd, not saved as a session); otherwise, or if that fails, the first line of the question."""
    first = re.sub(r"\s+", " ", (question or "").strip().split("\n")[0])
    fallback = first if len(first) <= 30 else first[:30].rstrip() + "…"
    exe = which(spec.get("cmd", [""])[0])
    if not (spec.get("title_cmd") and exe and get_setting("desktop_sync", False)):
        return fallback or "AI Arena"
    env = child_env()
    for k in spec.get("strip_env") or []:
        env.pop(k, None)
    ask = MT(lang, "title_prompt", q=question[:4000])
    try:
        r = subprocess.run([exe] + [ask if a == "{prompt}" else a for a in spec["title_cmd"]], capture_output=True,
                           text=True, timeout=30, env=env, stdin=subprocess.DEVNULL, cwd=tempfile.gettempdir())
        lines = [x.strip().strip("\"'“”「」*#").strip() for x in ANSI_RE.sub("", r.stdout or "").splitlines() if x.strip()]
        title = lines[0].rstrip("。.") if r.returncode == 0 and lines else ""
    except (OSError, subprocess.TimeoutExpired):
        title = ""
    return (title[:40] if title else fallback) or "AI Arena"


def run_in_tty(cmd, cwd, env, timeout=60):
    """Run a command with stdin, stdout and stderr on a pseudo-terminal, as if typed in Terminal
    (claude --desktop refuses to run when its output is redirected). Return (exit code or None, output)."""
    import pty, select
    master, slave = pty.openpty()
    try:
        p = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, cwd=cwd, env=env, start_new_session=True)
    finally:
        os.close(slave)
    out, end = [], time.time() + timeout
    while True:
        r, _, _ = select.select([master], [], [], 0.5)
        if r:
            try:
                b = os.read(master, 4096)
            except OSError:  # EIO once the child has exited
                b = b""
            if not b:
                break
            out.append(b.decode("utf-8", "replace"))
        elif p.poll() is not None:
            break
        if time.time() > end:
            p.kill()
            break
    os.close(master)
    try:
        rc = p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        rc = None
    return rc, ANSI_RE.sub("", "".join(out)).replace("\r", "").strip()


def continue_session(rid, tool, action, lang="en", background=False):
    """Continue a round's session outside Arena. action: app (desktop app), terminal, or command (text to copy).
    Returns (ok, message, command)."""
    spec = load_cfg()["tools"].get(tool) or {}
    label = spec.get("label") or tool.capitalize()
    sid, folder = session_for(rid, tool)
    if not sid:
        return False, M(lang, "no_session", label=label), ""
    exe = spec.get("cmd", [tool])[0]
    sub = lambda args: [a.replace("{session}", sid) for a in args]
    term = [exe] + sub(spec.get("continue_terminal") or [])
    if tool == "antigravity" and spec.get("continue_antigravity"):
        src_root = _antigravity_source_dir(sid)
        if src_root.name == ANTIGRAVITY_ARENA_APP_DIR and not any(a.startswith("--app_data_dir") for a in term):
            term = [exe, f"--app_data_dir={ANTIGRAVITY_ARENA_APP_DIR}"] + term[1:]
    command = f"cd {shlex.quote(folder)} && " + " ".join(shlex.quote(a) for a in term)
    if action == "command" or not spec.get("continue_terminal") and action == "terminal":
        return True, "", command
    if sys.platform != "darwin":
        return False, M(lang, "login_manual", cmd=command), command
    if action == "terminal":
        script = Path(tempfile.gettempdir()) / f"arena-continue-{tool}.command"
        script.write_text(f"#!/bin/bash\nexport PATH={shlex.quote(PATH_CACHE)}\ncd {shlex.quote(folder)} || exit 1\n"
                          + " ".join(shlex.quote(a) for a in term) + "\n", encoding="utf-8")
        script.chmod(0o755)
        subprocess.Popen(["/usr/bin/open", str(script)])  # .command files open in Terminal
        return True, M(lang, "continue_terminal", label=label), command
    app = spec.get("continue_app") or label
    if spec.get("continue_url"):
        url = spec["continue_url"].replace("{session}", sid)
        options = ["-g", "-b", "com.openai.codex"] if background else []
        r = subprocess.run(["/usr/bin/open", *options, url], capture_output=True, text=True,
                           timeout=15 if background else None)
        if r.returncode:
            return False, M(lang, "continue_fail", app=app, out=(r.stderr or r.stdout).strip()[-300:]), command
        return True, M(lang, "continue_url", app=app), command
    if spec.get("continue_antigravity"):
        title = _root_prompt_title(rid)
        with ANTIGRAVITY_DESKTOP_LOCK:
            ok, info, _, conflict = sync_antigravity_session(sid, folder=folder, title=title, open_app=not background, lang=lang)
        if not ok:
            return False, M(lang, "continue_fail", app=app, out=info), command
        # the app opened, but its copy has turns of its own: say that Arena's latest round was not copied over it
        return True, M(lang, "continue_url", app=app) + (" " + M(lang, "antigravity_desktop_conflict") if conflict else ""), command
    if spec.get("continue_desktop"):
        path = which(exe)
        if not path:
            return False, M(lang, "cmd_missing", exe=exe, cfg=CFG_PATH.name), command
        env = child_env()
        for k in spec.get("strip_env") or []:
            env.pop(k, None)
        rc, out = run_in_tty([path] + sub(spec["continue_desktop"]), folder if Path(folder).is_dir() else None, env)
        if rc is None:
            return False, M(lang, "continue_fail", app=app, out="timeout"), command
        if rc:
            key = "continue_old" if re.search(r"unknown option", out, re.I) else "continue_fail"
            return False, M(lang, key, app=app, out=out[-400:]), command
        return True, M(lang, "continue_url", app=app), command
    return False, M(lang, "continue_none", label=label), command


# ---------------- Database ----------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, created_at REAL, prompt TEXT, cwd TEXT,
  tag TEXT, tools TEXT, winner TEXT, models TEXT DEFAULT '', efforts TEXT DEFAULT '',
  thread TEXT DEFAULT '', parent TEXT DEFAULT '', chat INTEGER DEFAULT 0, attachments TEXT DEFAULT '',
  peers INTEGER DEFAULT 0, workdir TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS outputs(run_id TEXT, tool TEXT, status TEXT, seconds REAL, output TEXT,
  log TEXT, cmd TEXT, model TEXT DEFAULT '', actual_model TEXT DEFAULT '', effort TEXT DEFAULT '',
  session TEXT DEFAULT '', PRIMARY KEY(run_id, tool));
CREATE TABLE IF NOT EXISTS ratings(run_id TEXT, tool TEXT, score INTEGER, note TEXT,
  PRIMARY KEY(run_id, tool));
CREATE TABLE IF NOT EXISTS judgments(run_id TEXT PRIMARY KEY, judge TEXT, model TEXT, status TEXT, best TEXT,
  reason TEXT, mapping TEXT, result TEXT, raw TEXT, seconds REAL, created_at REAL);
CREATE TABLE IF NOT EXISTS judge_scores(run_id TEXT, tool TEXT, overall REAL, detail TEXT, comment TEXT,
  PRIMARY KEY(run_id, tool));
CREATE TABLE IF NOT EXISTS prompts(id TEXT PRIMARY KEY, title TEXT, body TEXT, category TEXT DEFAULT '',
  pinned INTEGER DEFAULT 0, uses INTEGER DEFAULT 0, created_at REAL, updated_at REAL, last_used REAL DEFAULT 0,
  seed TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
"""
DB_LOCK = threading.Lock()


def migrate(c):  # add missing columns to older databases
    for table, col in (("runs", "models"), ("outputs", "model"), ("outputs", "actual_model"),
                       ("runs", "efforts"), ("outputs", "effort"), ("runs", "thread"), ("runs", "parent"),
                       ("outputs", "session"), ("runs", "attachments"), ("runs", "workdir")):
        if col not in [r[1] for r in c.execute(f"PRAGMA table_info({table})")]:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT DEFAULT ''")
    for col in ("chat", "peers"):
        if col not in [r[1] for r in c.execute("PRAGMA table_info(runs)")]:
            c.execute(f"ALTER TABLE runs ADD COLUMN {col} INTEGER DEFAULT 0")
    if "seed" not in [r[1] for r in c.execute("PRAGMA table_info(prompts)")]:
        c.execute("ALTER TABLE prompts ADD COLUMN seed TEXT DEFAULT ''")
    # Older versions stored some statuses as Chinese words; convert them to the English codes used now.
    for old, new in LEGACY_STATUS.items():
        c.execute("UPDATE outputs SET status=? WHERE status=?", (new, old))
    c.commit()


LEGACY_STATUS = {"\u672a\u5b89\u88c5": "not_installed", "\u542f\u52a8\u5931\u8d25": "start_failed",
                 "\u8d85\u65f6": "timeout", "\u5df2\u53d6\u6d88": "canceled", "\u5df2\u4e2d\u65ad": "interrupted"}


def q(sql, args=(), one=False):
    with DB_LOCK:
        c = sqlite3.connect(DB_PATH, timeout=10)
        c.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in c.execute(sql, args).fetchall()]
            c.commit()
        finally:
            c.close()
    return (rows[0] if rows else None) if one else rows


# ---------------- Prompt library ----------------
SEED_KEYS = list(LOCALES["en"].get("prompts", {}))  # catalog order comes from locales/en.json


def seed_text(lang, key):
    """(category, title, text) of a built-in prompt in the given language."""
    return tuple(loc(lang, "prompts", key) or ("", key, ""))


SEED_BASE_TIME = 1_000_000_000  # built-in prompts sort after the user's own prompts, in catalog order


def _seeded():
    r = q("SELECT v FROM settings WHERE k='prompt_seeds'", one=True)
    return set(json.loads(r["v"])) if r else set()


def _add_seeds(keys):
    for i, k in enumerate(SEED_KEYS):
        if k in keys:
            cat, title, body = seed_text("en", k)
            q("INSERT INTO prompts(id, title, body, category, created_at, updated_at, seed) VALUES(?,?,?,?,?,?,?)",
              (uuid.uuid4().hex[:12], title, body, cat, SEED_BASE_TIME - i, SEED_BASE_TIME - i, k))


def ensure_seeds(restore=False):
    """Add built-in prompts that were never added before (deleted ones stay deleted unless "Restore built-in prompts" is used). Return how many were added."""
    with SEED_LOCK:
        seeded = _seeded()
        if not seeded and q("SELECT v FROM settings WHERE k='prompts_seeded'", one=True):
            # the 5 examples added by the previous version have no seed key: recognize them by content and tag them
            for row in q("SELECT id, title, body FROM prompts WHERE seed=''"):
                for i, k in enumerate(SEED_KEYS):
                    if (row["title"], row["body"]) in {seed_text(c, k)[1:] for c in LANGS}:
                        q("UPDATE prompts SET seed=?, created_at=?, updated_at=? WHERE id=?",
                          (k, SEED_BASE_TIME - i, SEED_BASE_TIME - i, row["id"]))
                        seeded.add(k)
            seeded |= {"explain", "compare-options", "code-review", "summarize-attachments", "fact-check"}
        present = {r["seed"] for r in q("SELECT seed FROM prompts WHERE seed<>''")}
        todo = {k for k in SEED_KEYS if k not in present and (restore or k not in seeded)}
        _add_seeds(todo)
        q("INSERT OR REPLACE INTO settings(k, v) VALUES('prompt_seeds', ?)", (json.dumps(sorted(seeded | todo)),))
        return len(todo)


def list_prompts(lang="en"):
    ensure_seeds()
    rows = q("SELECT * FROM prompts ORDER BY pinned DESC, created_at DESC")
    for r in rows:  # built-in prompts are shown in the interface language
        if r.get("seed") in SEED_KEYS:
            r["category"], r["title"], r["body"] = seed_text(lang, r["seed"])
    return rows


SEED_LOCK = threading.Lock()


def save_prompt(b):
    title, body = str(b.get("title") or "").strip()[:200], str(b.get("body") or "").strip()
    if not body:
        raise ValueError("empty")
    title = title or body.splitlines()[0][:40]
    cat, now = str(b.get("category") or "").strip()[:40], time.time()
    pid = str(b.get("id") or "")
    if pid and q("SELECT 1 FROM prompts WHERE id=?", (pid,), one=True):
        q("UPDATE prompts SET title=?, body=?, category=?, pinned=?, updated_at=?, seed='' WHERE id=?",
          (title, body, cat, int(bool(b.get("pinned"))), now, pid))
    else:
        pid = uuid.uuid4().hex[:12]
        q("INSERT INTO prompts(id, title, body, category, pinned, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
          (pid, title, body, cat, int(bool(b.get("pinned"))), now, now))
    return q("SELECT * FROM prompts WHERE id=?", (pid,), one=True)


# ---------------- Run management ----------------
class Run:
    def __init__(self, rid, tools):
        self.id, self.events, self.cond = rid, [], threading.Condition()
        self.pending, self.procs = set(tools), {}
        self.cancelled, self.finished_at = False, None
        self.judge, self.judge_model, self.lang = False, "", "en"

    def emit(self, ev):
        with self.cond:
            self.events.append(ev)
            self.cond.notify_all()


RUNS = {}


class ClaudeStream:
    """Parse the JSONL from `claude -p --output-format stream-json`; non-JSON lines are passed through as text."""

    def __init__(self, lang="en"):
        self.buf, self.delta, self.text_seen, self.lang, self.had_error = "", False, False, lang, False

    def feed(self, chunk):
        self.buf += chunk
        out = []
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            out += self.line(line)
        return out

    def flush(self):
        rest, self.buf = self.buf, ""
        return self.line(rest)

    def line(self, line):
        line = line.strip()
        if not line:
            return []
        try:
            o = json.loads(line)
        except ValueError:
            return [("out", line + "\n")]
        t = o.get("type")
        if t == "stream_event":
            ev = o.get("event", {})
            if ev.get("type") == "content_block_start":
                cb = ev.get("content_block", {})
                if cb.get("type") == "tool_use":
                    return [("log", f"[tool] {cb.get('name')}\n")]
                if cb.get("type") == "text" and self.delta:
                    return [("out", "\n\n")]
            if ev.get("type") == "content_block_delta" and ev.get("delta", {}).get("type") == "text_delta":
                self.delta = True
                return [("out", ev["delta"].get("text", ""))]
            return []
        if t == "assistant":
            res = []
            for b in o.get("message", {}).get("content", []):
                if b.get("type") == "tool_use":
                    res.append(("log", f"[tool] {b.get('name')} {json.dumps(b.get('input'), ensure_ascii=False)[:300]}\n"))
                elif b.get("type") == "text" and not self.delta:
                    res.append(("out", ("\n\n" if self.text_seen else "") + b.get("text", "")))
                    self.text_seen = True
            return res
        if t == "system" and o.get("subtype") == "init":
            return [("meta", o.get("model") or ""), ("session", o.get("session_id") or ""),
                    ("log", f"[init] model={o.get('model')}\n")]
        if t == "result":
            res = [("session", o.get("session_id") or "")]
            if o.get("is_error"):
                self.had_error = True
                msg = str(o.get("result") or o.get("error") or "").strip()
                if msg:
                    res.append(("log", M(self.lang, "tag_err") + msg + "\n"))
            elif not self.delta and not self.text_seen and o.get("result"):
                res.append(("out", o["result"]))
            res.append(("log", f"[result] turns={o.get('num_turns')} cost=${o.get('total_cost_usd')} "
                               f"duration={o.get('duration_ms')}ms\n"))
            return res
        if t == "error":
            self.had_error = True
            msg = o.get("error") or o.get("message") or o
            txt = msg if isinstance(msg, str) else json.dumps(msg, ensure_ascii=False)
            return [("log", M(self.lang, "tag_err") + txt[:500] + "\n")]
        return []


class LineParser:
    def __init__(self, lang="en"):
        self.buf, self.lang, self.had_error = "", lang, False

    def feed(self, chunk):
        self.buf += chunk
        out = []
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            out += self._line(line)
        return out

    def flush(self):
        rest, self.buf = self.buf, ""
        return self._line(rest)

    def _line(self, line):
        line = line.strip()
        if not line:
            return []
        try:
            o = json.loads(line)
        except ValueError:
            return [("out", line + "\n")]
        return self.event(o) if isinstance(o, dict) else []


class CodexJson(LineParser):
    """Parse the JSONL from `codex exec --json` (thread.started / item.* / turn.*)."""

    def __init__(self, lang="en"):
        super().__init__(lang)
        self.sent, self.any_out = {}, False
        self.in_turn = False

    def event(self, o):
        t = o.get("type", "")
        if t == "turn.started" or t.startswith("item."):
            self.in_turn = True
        elif t in ("turn.completed", "turn.failed", "turn.aborted"):
            self.in_turn = False
        if t == "thread.started":
            return [("session", o.get("thread_id") or "")]
        if t.startswith("item."):
            it = o.get("item") or {}
            ty, iid = it.get("type"), it.get("id", "")
            if ty in ("agent_message", "assistant_message") and it.get("text"):
                txt, prev = it["text"], self.sent.get(iid, "")
                delta = txt[len(prev):] if txt.startswith(prev) else txt
                sep = "\n\n" if (not prev and self.any_out) else ""
                self.sent[iid] = txt
                if delta:
                    self.any_out = True
                    return [("out", sep + delta)]
                return []
            if t == "item.completed" and ty == "reasoning" and it.get("text"):
                return [("log", M(self.lang, "tag_think") + it["text"][:500] + "\n")]
            if t == "item.started" and ty == "command_execution":
                return [("log", M(self.lang, "tag_cmd") + f"{it.get('command', '')}\n")]
            if ty == "error":
                self.had_error = True
                return [("log", M(self.lang, "tag_err") + f"{it.get('message', '')}\n")]
            return []
        if t == "turn.completed":
            return [("log", M(self.lang, "tag_usage") + f"{json.dumps(o.get('usage') or {}, ensure_ascii=False)}\n")]
        if t in ("turn.failed", "error"):
            self.had_error = True
            return [("log", f"[{t}] {json.dumps(o.get('error') or o.get('message') or o, ensure_ascii=False)[:500]}\n")]
        return []


def deep_find(o, keys, depth=0):
    """Find the first non-empty string field in nested dicts / lists."""
    if depth > 6:
        return ""
    if isinstance(o, dict):
        for k in keys:
            v = o.get(k)
            if isinstance(v, str) and v.strip():
                return v
        for v in o.values():
            r = deep_find(v, keys, depth + 1)
            if r:
                return r
    elif isinstance(o, list):
        for v in o:
            r = deep_find(v, keys, depth + 1)
            if r:
                return r
    return ""


class AgyStream(LineParser):
    """Parse the NDJSON from `agy -p … --output-format stream-json` (init / step_update / result).
    Documented field locations are tried first, then a recursive search over the whole event; if still no text
    is found, the raw output is written to the process log."""

    def __init__(self, lang="en"):
        super().__init__(lang)
        self.got, self.raw, self.out_any, self.auth_prompted = False, [], False, False

    def _line(self, line):
        s = line.strip()
        if s and len(self.raw) < 200:
            self.raw.append(s[:1500])
        if s and not self.got and (self.auth_prompted or INTERACTIVE_AUTH_PROMPT_RE.search(ANSI_RE.sub("", s))):
            try:
                json.loads(s)
            except ValueError:
                self.auth_prompted = True
                return [("log", s + "\n")]
        res = super()._line(line)
        if any(k == "out" and v for k, v in res):
            self.out_any = True
        return res

    def flush(self):
        res = super().flush()
        if any(k == "out" and v for k, v in res):
            self.out_any = True
        if not self.out_any and self.raw:
            res.append(("log", M(self.lang, "agy_raw") + "\n".join(self.raw[:120]) + "\n"))
        return res

    def event(self, o):
        ev = str(o.get("event") or o.get("type") or o.get("kind") or "")
        d = o.get("data") if isinstance(o.get("data"), dict) else o
        res = []
        cid = deep_find(o, ("conversation_id", "conversationId"))
        if cid:
            res.append(("session", cid))
        if ev == "init":
            model = deep_find(o, ("model", "model_name", "modelName"))
            if model:
                res.append(("meta", model))
        elif ev == "step_update":
            blob = json.dumps(o, ensure_ascii=False)
            is_answer = d.get("step_type") == "agent_response" or "agent_response" in blob or "AGENT_RESPONSE" in blob
            delta = deep_find(o, ("text_delta", "textDelta", "delta"))
            if is_answer and delta:
                self.got = True
                res.append(("out", delta))
            elif d.get("step_type") and d.get("status") == "DONE":
                res.append(("log", M(self.lang, "tag_step") + f"{d.get('step_type')}\n"))
        elif ev == "result":
            if not self.got:
                resp = deep_find(o, ("response", "text", "content", "output", "answer", "message"))
                if resp:
                    res.append(("out", resp))
            status = deep_find(o, ("status",))
            if status and status.upper() != "SUCCESS":
                self.had_error = True
                res.append(("log", M(self.lang, "tag_status") + f"{status} {deep_find(o, ('error',))}\n"))
            usage = o.get("usage") or d.get("usage")
            if usage:
                res.append(("log", M(self.lang, "tag_usage") + f"{json.dumps(usage, ensure_ascii=False)}\n"))
        elif ev == "error":
            self.had_error = True
            err = deep_find(o, ("error", "message", "detail")) or json.dumps(o, ensure_ascii=False)[:500]
            res.append(("log", M(self.lang, "tag_err") + f"{err}\n"))
        return res


PARSERS = {"claude_stream": ClaudeStream, "codex_json": CodexJson, "agy_stream": AgyStream}



# ---------------- Attachments ----------------
MAX_UPLOAD_MB = 50
FILE_CHARS = 60000      # maximum characters per attachment included in the question
TOTAL_CHARS = 100000    # total for all attachments (command-line arguments have a length limit)
TEXT_EXT = {".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl", ".xml", ".html", ".htm", ".yaml", ".yml",
            ".log", ".ini", ".toml", ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".go", ".rs", ".c", ".cpp", ".h",
            ".cs", ".rb", ".php", ".sh", ".sql", ".swift", ".kt", ".css", ".scss", ".vue", ".r", ".m", ".tex", ".srt", ".vtt"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".bmp", ".tiff", ".svg"}
KIND = {".docx": "Word", ".doc": "Word", ".xlsx": "Excel", ".xlsm": "Excel", ".xls": "Excel", ".pptx": "PowerPoint",
        ".pdf": "PDF", ".rtf": "RTF", ".odt": "ODT", ".csv": "CSV"}
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
SS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
RN = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def safe_name(name):
    name = os.path.basename(str(name or "").replace("\\", "/")).strip().lstrip(".")
    name = re.sub(r'[\x00-\x1f/:*?"<>|]', "_", name)[:120]
    return name or "file"


def _docx_text(path):
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    out = []

    def para(p):
        parts = []
        for el in p.iter():
            if el.tag == W + "t" and el.text:
                parts.append(el.text)
            elif el.tag == W + "tab":
                parts.append("\t")
            elif el.tag in (W + "br", W + "cr"):
                parts.append("\n")
        return "".join(parts)

    body = root.find(W + "body")
    for el in (body if body is not None else []):
        if el.tag == W + "p":
            out.append(para(el))
        elif el.tag == W + "tbl":
            for tr in el.iter(W + "tr"):
                out.append(" | ".join(" ".join(para(p) for p in tc.iter(W + "p")).strip() for tc in tr.findall(W + "tc")))
            out.append("")
    return "\n".join(out)


def _xlsx_text(path, max_rows=3000):
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(SS + "si"):
                shared.append("".join(t.text or "" for t in si.iter(SS + "t")))
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rels = {}
        if "xl/_rels/workbook.xml.rels" in names:
            for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels")):
                rels[r.get("Id")] = r.get("Target", "")
        out = []
        for sh in wb.iter(SS + "sheet"):
            target = rels.get(sh.get(RN + "id"), "")
            target = target.lstrip("/")
            target = target if target.startswith("xl/") else "xl/" + target
            if target not in names:
                continue
            out.append(f"## {sh.get('name')}")
            n = 0
            for row in ET.fromstring(z.read(target)).iter(SS + "row"):
                cells = []
                for c in row.findall(SS + "c"):
                    t, v = c.get("t"), c.find(SS + "v")
                    if t == "s" and v is not None:
                        val = shared[int(v.text)] if v.text and v.text.isdigit() and int(v.text) < len(shared) else ""
                    elif t == "inlineStr":
                        val = "".join(x.text or "" for x in c.iter(SS + "t"))
                    else:
                        val = v.text if v is not None and v.text is not None else ""
                    if val == "" and c.find(SS + "f") is not None and c.find(SS + "f").text:
                        val = "=" + c.find(SS + "f").text  # formula without a cached result: show the formula itself
                    cells.append(val)
                while cells and cells[-1] == "":
                    cells.pop()
                if cells:
                    out.append("\t".join(cells))
                    n += 1
                    if n >= max_rows:
                        out.append("…")
                        break
            out.append("")
    return "\n".join(out)


def _pptx_text(path):
    with zipfile.ZipFile(path) as z:
        slides = sorted((n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                        key=lambda n: int(re.findall(r"\d+", n)[-1]))
        out = []
        for i, n in enumerate(slides, 1):
            root = ET.fromstring(z.read(n))
            paras = ["".join(t.text or "" for t in p.iter(A_NS + "t")) for p in root.iter(A_NS + "p")]
            out.append(f"## Slide {i}\n" + "\n".join(x for x in paras if x.strip()))
    return "\n\n".join(out)


JXA_PDF = """ObjC.import('Quartz'); function run(a){var d=$.PDFDocument.alloc.initWithURL($.NSURL.fileURLWithPath(a[0]));
return d.isNil()?'':ObjC.unwrap(d.string);}"""


def _pdf_text(path):
    exe = shutil.which("pdftotext", path=PATH_CACHE)
    if exe:
        r = subprocess.run([exe, "-layout", "-enc", "UTF-8", str(path), "-"], capture_output=True, timeout=120)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.decode("utf-8", "replace"), "pdftotext"
    if sys.platform == "darwin":  # PDFKit ships with macOS; nothing to install
        r = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", JXA_PDF, str(path)],
                           capture_output=True, timeout=120)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.decode("utf-8", "replace"), "PDFKit"
    return "", ""


def _read_text_file(path):
    raw = Path(path).read_bytes()
    for enc in ("utf-8-sig", "gb18030", "shift_jis", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def extract_text(path):
    """Return (text, method). When nothing can be extracted the text is empty; tools can still open the original file by path."""
    ext = Path(path).suffix.lower()
    try:
        if ext in TEXT_EXT:
            return _read_text_file(path), "text"
        if ext == ".docx":
            return _docx_text(path), "docx"
        if ext in (".xlsx", ".xlsm"):
            return _xlsx_text(path), "xlsx"
        if ext == ".pptx":
            return _pptx_text(path), "pptx"
        if ext == ".pdf":
            return _pdf_text(path)
        if ext in (".doc", ".rtf", ".odt", ".rtfd", ".webarchive") and sys.platform == "darwin":
            r = subprocess.run(["/usr/bin/textutil", "-convert", "txt", "-stdout", str(path)], capture_output=True, timeout=120)
            if r.returncode == 0:
                return r.stdout.decode("utf-8", "replace"), "textutil"
    except Exception as e:
        return "", f"error: {e}"
    return "", ""


def save_upload(name, stream, length):
    """Write an upload to the staging area, extract its text, and return the attachment info."""
    uid = uuid.uuid4().hex[:12]
    d = ATTACH_DIR / "_staging" / uid
    d.mkdir(parents=True, exist_ok=True)
    name = safe_name(name)
    path = d / name
    left = length
    with open(path, "wb") as f:
        while left > 0:
            chunk = stream.read(min(1 << 20, left))
            if not chunk:
                break
            f.write(chunk)
            left -= len(chunk)
    text, method = extract_text(path)
    text = re.sub(r"\n{3,}", "\n\n", text.replace("\r\n", "\n")).strip()
    (d / "_text.txt").write_text(text, encoding="utf-8")
    ext = path.suffix.lower()
    meta = {"id": uid, "name": name, "size": path.stat().st_size, "ext": ext,
            "kind": "image" if ext in IMAGE_EXT else KIND.get(ext, "text" if ext in TEXT_EXT else "file"),
            "chars": len(text), "method": method if text else ""}
    (d / "_meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return meta


def claim_attachments(ids, rid, lang):
    """Move staged attachments into this round's folder and return the list of attachment info."""
    metas = []
    for uid in [str(x) for x in ids or []][:20]:
        if not re.fullmatch(r"[0-9a-f]{12}", uid):
            continue
        src = ATTACH_DIR / "_staging" / uid
        if not (src / "_meta.json").exists():
            raise ValueError(M(lang, "attach_missing", name=uid))
        dst = ATTACH_DIR / rid / uid
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        meta = json.loads((dst / "_meta.json").read_text(encoding="utf-8"))
        meta["path"] = str(dst / meta["name"])
        metas.append(meta)
    return metas


def attachment_block(metas, lang, budget=TOTAL_CHARS, per_file=FILE_CHARS, with_paths=True):
    """Build one block of text from the attachments: the extracted content plus the original file paths (tools may open them read-only)."""
    if not metas:
        return ""
    lines = [MT(lang, "attach_intro_paths" if with_paths else "attach_intro_text", n=len(metas)), ""]
    left = budget
    for i, m in enumerate(metas, 1):
        lines.append(MT(lang, "attach_header", i=i, name=m["name"], kind=m["kind"], chars=f"{m['chars']:,}"))
        if with_paths and m.get("path"):
            lines.append(MT(lang, "attach_path") + m["path"])
        text = ""
        try:
            text = (Path(m["path"]).parent / "_text.txt").read_text(encoding="utf-8")
        except Exception:
            pass
        if not text:
            lines.append(MT(lang, "attach_no_text_paths" if with_paths else "attach_no_text"))
        else:
            cap = max(0, min(per_file, left))
            if len(text) > cap:
                text = text[:cap] + MT(lang, "attach_trunc_paths" if with_paths else "attach_trunc", cap=f"{cap:,}")
            left -= min(len(text), cap)
            lines.append(text)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n\n"


def copy_attachments(src_rid):
    """On rerun: copy a round's attachments back to staging and return the new attachment IDs."""
    r = q("SELECT attachments FROM runs WHERE id=?", (src_rid,), one=True)
    ids = []
    for m in json.loads((r or {}).get("attachments") or "[]"):
        src = ATTACH_DIR / safe_name(src_rid) / safe_name(m.get("id", ""))
        if not (src / "_meta.json").exists():
            continue
        uid = uuid.uuid4().hex[:12]
        dst = ATTACH_DIR / "_staging" / uid
        shutil.copytree(src, dst)
        meta = json.loads((dst / "_meta.json").read_text(encoding="utf-8"))
        meta["id"] = uid
        (dst / "_meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        ids.append(uid)
    return ids


def cleanup_staging(max_age=86400):
    st = ATTACH_DIR / "_staging"
    if st.exists():
        for d in st.iterdir():
            try:
                if time.time() - d.stat().st_mtime > max_age:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass


PEER_CHARS, PEERS_TOTAL = 12000, 36000


def peer_block(peers, lang="en"):
    """For follow-ups: give the current tool the other models' answers from the previous round (labeled by model) for cross-model comparison."""
    if not peers:
        return ""
    parts = [MT(lang, "peers_intro")]
    left = PEERS_TOTAL
    for name, text in peers:
        cap = max(2000, min(PEER_CHARS, left))
        text = text.strip()
        if len(text) > cap:
            text = text[:cap] + MT(lang, "truncated")
        left -= len(text)
        parts.append(MT(lang, "peer_header", name=name) + f"\n{text}\n")
    return "\n".join(parts) + "\n"


def build_transcript(history, prompt, lang="en"):
    parts = [MT(lang, "transcript_intro")]
    for i, (q_, a_) in enumerate(history, 1):
        a_ = (a_ or MT(lang, "no_answer")).strip()
        if len(a_) > 6000:
            a_ = a_[:6000] + MT(lang, "truncated")
        parts.append(MT(lang, "transcript_round", i=i, q=q_, a=a_))
    parts.append(MT(lang, "new_question", prompt=prompt))
    return "\n".join(parts)


def kill(p):
    try:
        if os.name == "posix":
            os.killpg(p.pid, signal.SIGTERM)
        else:
            p.terminate()
    except Exception:
        pass


MODEL_RE = re.compile(r"(?m)^\s*model:\s*([\w.\-:/@]+)")  # e.g. "model: gpt-…" printed by Codex on stderr


def exec_tool(run, name, spec, prompt, cwd, timeout, model="", effort="", session="", history=None, chat=False,
              peers=None,
              attach="", attach_dir="", attach_n=0, idle_timeout=None):
    base, extra, note = list(spec["cmd"]), [], ""
    lang = getattr(run, "lang", "en")
    chat_in_system = chat and bool(spec.get("system_prompt_args"))
    if chat_in_system:  # keeps the conversation clean: the tool's history shows only the question
        instructions = MT(lang, "chat_prefix").strip()
        toml_string = json.dumps(instructions, ensure_ascii=False)
        extra += [a.replace("{toml_text}", toml_string) if "{toml_text}" in a else a.replace("{text}", instructions)
                  for a in spec["system_prompt_args"]]
    if spec.get("name_args") and not session:  # a new session gets a title that sums up the question
        title = session_title(spec, prompt, lang)
        extra += [a.replace("{name}", title) for a in spec["name_args"]]
        note += M(lang, "title_note", title=title)
    if attach_dir and cwd and spec.get("add_dir_args"):  # the tool runs in the workspace, so also allow reading the attachments folder
        extra += [a.replace("{dir}", attach_dir) for a in spec["add_dir_args"]]
    if name == "antigravity" and spec.get("continue_antigravity") and cwd:
        ag_sync_on = bool(get_setting("antigravity_desktop_sync", False))
        src_root = _antigravity_source_dir(session) if session else (Path.home() / ".gemini" / ANTIGRAVITY_ARENA_APP_DIR)
        use_arena_dir = src_root.name == ANTIGRAVITY_ARENA_APP_DIR if session else ag_sync_on
        if use_arena_dir and not any(a.startswith("--app_data_dir") for a in (*base, *extra)):
            extra += [f"--app_data_dir={ANTIGRAVITY_ARENA_APP_DIR}"]
        try:  # optional extra: a failed lookup must not keep the tool from running
            ag_pid = ensure_antigravity_project(cwd)[0] if ag_sync_on else ""
        except Exception as exc:
            ag_pid = ""
            print(f"[Antigravity] project lookup skipped: {exc}", flush=True)
        if ag_pid and "--project" not in (*base, *extra):
            extra += ["--project", ag_pid]
    if model and spec.get("model_flag"):
        extra += [spec["model_flag"], model]
    if effort and spec.get("effort_args"):
        extra += [a.replace("{effort}", effort) for a in spec["effort_args"]]
    if (chat and name == "codex" and base[1:2] == ["exec"]
            and not any(arg.startswith("model_verbosity=") for arg in (*base, *extra))):
        extra += ["-c", 'model_verbosity="high"']
    rargs = [a.replace("{session}", session) for a in spec.get("resume_args") or []] if session else []
    if rargs and spec.get("resume_pos") != "prompt":
        extra += rargs
    if extra:
        i = base.index("{prompt}") if "{prompt}" in base else len(base)
        if i > 0 and base[i - 1].startswith("-"):  # e.g. agy -p {prompt}: insert before -p so "-p question" stays together
            i -= 1
        base[i:i] = extra
    if rargs and spec.get("resume_pos") == "prompt":  # subcommand form: placed right before the question
        resume_index = base.index("{prompt}") if "{prompt}" in base else len(base)
        base[resume_index:resume_index] = rargs
    if rargs:
        note = M(lang, "resume_native", name=name, sid=session[:12])
    elif history:
        prompt = build_transcript(history, prompt, lang)
        note = M(lang, "resume_transcript", n=len(history))
    pblock = peer_block(peers, lang)
    if attach or pblock:  # attachment content and the other models' answers go before the question
        prompt = attach + pblock + MT(lang, "question_label") + prompt
    if pblock:
        note += M(lang, "peers_note", names=", ".join(n for n, _ in peers))
    uses_openai = spec.get("transport") == "openai_responses"
    if chat and not uses_openai:  # chat mode: instructions are added only when sending to the tool; the stored question stays unchanged
        if not chat_in_system and not rargs:  # a native resume already holds the instructions from the first turn; repeating them would bloat every follow-up
            prompt = MT(lang, "chat_prefix") + (prompt if attach or pblock else MT(lang, "question_label") + prompt)
        note += M(lang, "chat_note")
    cmd = [prompt if a == "{prompt}" else a.replace("{prompt}", prompt) for a in base]
    if uses_openai:
        options = ["--lang", lang]
        if chat:
            options += ["--instructions", MT(lang, "chat_prefix").strip()]
            note += M(lang, "chat_note")
        cmd = [sys.executable, str(HERE / "arena_openai.py"), *options, *cmd[1:-1]]
    shown = " ".join(shlex.quote(a) for a in base)
    t0 = time.monotonic()
    run.emit({"tool": name, "type": "start", "cmd": shown, "model": model, "effort": effort})
    if attach:
        note += M(lang, "attach_note", n=attach_n or 1, chars=f"{len(attach):,}")
    env = child_env()
    stripped = [k for k in spec.get("strip_env") or [] if env.pop(k, None) is not None]
    if stripped:  # e.g. ANTHROPIC_API_KEY would override the claude.ai subscription sign-in
        note += M(lang, "env_stripped", names=", ".join(stripped))
    if note:
        run.emit({"tool": name, "type": "log", "data": note})
    if uses_openai:
        env["OPENAI_API_KEY"] = os.environ.get("ARENA_OPENAI_API_KEY", "")

    if idle_timeout is None:
        idle_timeout = DEFAULT_CFG["idle_timeout"]

    def attempt(seconds):
        return _stream_command(run, name, spec, cmd, cwd, seconds, lang, env, uses_openai, prompt, idle_timeout=idle_timeout)

    status, output, attempt_log, actual, sess = attempt(timeout)
    remaining = timeout - (time.monotonic() - t0)
    if (name == "codex" and base[1:2] == ["exec"] and spec.get("resume_pos") == "prompt"
            and rargs == ["resume", session] and UUID_RE.fullmatch(session)
            and status.startswith("exit ") and not (sess or output or run.cancelled) and remaining > 0
            and f"thread/resume failed: thread {session} already has an active writer" in attempt_log):
        # Resume failed before a turn started. Fork the native history without taking over its writer.
        notice = M(lang, "codex_writer_fork")
        note += attempt_log + notice
        run.emit({"tool": name, "type": "log", "data": notice})
        base[resume_index] = cmd[resume_index] = "fork"
        shown = " ".join(shlex.quote(a) for a in base)
        status, output, attempt_log, actual, sess = attempt(remaining)
    _record_run_health(name, status, attempt_log, output)
    secs = round(time.monotonic() - t0, 1)
    q("INSERT OR REPLACE INTO outputs(run_id, tool, status, seconds, output, log, cmd, model, actual_model, effort, session) "
      "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
      (run.id, name, status, secs, output, note + attempt_log, shown, model, actual, effort, sess))
    run.emit({"tool": name, "type": "done", "status": status, "seconds": secs})
    if status == "ok" and sess and (spec.get("continue_desktop") or spec.get("continue_antigravity") or (name == "codex" and spec.get("continue_url"))):
        threading.Thread(target=desktop_sync, args=(run.id, lang, name), daemon=True).start()
    _finish_tool(run, name)


def _stream_command(run, name, spec, cmd, cwd, timeout, lang, env, uses_openai, prompt, idle_timeout=0):
    status = "ok"
    out, log = [], []
    actual, errhead, sess = [""], [""], [""]
    exe = sys.executable if uses_openai else which(cmd[0])
    use_pty = bool(spec.get("pty")) and os.name == "posix"
    out_fd = None
    api_input = None
    try:
        if not exe:
            raise FileNotFoundError(cmd[0])
        if cwd and not os.path.isdir(cwd):  # Popen reports a missing folder as FileNotFoundError too, which would read as "not installed"
            raise NotADirectoryError(M(lang, "no_dir", d=cwd))
        if uses_openai:
            api_input = tempfile.TemporaryFile()
            api_input.write(prompt.encode("utf-8"))
            api_input.seek(0)
        if use_pty:
            import pty, termios, fcntl, struct
            out_fd, slave = pty.openpty()
            attrs = termios.tcgetattr(slave)
            attrs[1] &= ~termios.OPOST  # do not turn \n into \r\n
            termios.tcsetattr(slave, termios.TCSANOW, attrs)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 200, 400, 0, 0))  # wider, to avoid line wrapping
            env["TERM"] = "dumb"
            try:
                p = subprocess.Popen([exe] + cmd[1:], stdout=slave, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                     cwd=cwd, env=env, start_new_session=True)
            finally:
                os.close(slave)
        else:
            p = subprocess.Popen([exe] + cmd[1:], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 stdin=api_input if uses_openai else subprocess.DEVNULL,
                                 cwd=cwd, env=env, start_new_session=(os.name == "posix"))
    except FileNotFoundError:
        p, status = None, "not_installed"
        log.append(M(lang, "cmd_missing", exe=cmd[0], cfg=CFG_PATH.name))
    except Exception as e:
        p, status = None, "start_failed"
        log.append(f"{e}\n")
    finally:
        if api_input is not None:
            api_input.close()
    if p:
        run.procs[name] = p
        if run.cancelled:
            kill(p)
        parser = PARSERS[spec["parser"]](lang) if spec.get("parser") in PARSERS else None
        ptx = PtyText() if use_pty else None

        def push(kind, text):
            if kind == "session":
                if text:
                    sess[0] = text
                return
            if kind == "meta":
                if text and not actual[0]:
                    actual[0] = text
                    run.emit({"tool": name, "type": "meta", "model": text})
                return
            if text:
                (out if kind == "out" else log).append(text)
                run.emit({"tool": name, "type": kind, "data": text})

        last_activity = [time.monotonic()]
        auth_prompt = threading.Event()

        def pump(fd, is_err):
            dec = codecs.getincrementaldecoder("utf-8")("replace")
            while True:
                try:
                    b = os.read(fd, 4096)
                except OSError:  # the pseudo-terminal returns EIO after the child process exits
                    b = b""
                if b:
                    last_activity[0] = time.monotonic()
                txt = dec.decode(b, final=not b)
                if ptx and not is_err:
                    txt = ptx.feed(txt) + ("" if b else ptx.flush())
                if is_err:
                    push("log", txt)
                    if not actual[0] and len(errhead[0]) < 8000:
                        errhead[0] += txt
                        m = MODEL_RE.search(errhead[0])
                        if m:
                            push("meta", m.group(1))
                    if not out and not auth_prompt.is_set() and INTERACTIVE_AUTH_PROMPT_RE.search(ANSI_RE.sub("", "".join(log[-20:]))):
                        auth_prompt.set()
                else:
                    for k, v in (parser.feed(txt) if parser else [("out", txt)]):
                        push(k, v)
                    if not auth_prompt.is_set():
                        if not out and log and INTERACTIVE_AUTH_PROMPT_RE.search(ANSI_RE.sub("", "".join(log[-20:]))):
                            auth_prompt.set()
                        elif not getattr(parser, "got", False) and len(out) <= 20 and INTERACTIVE_AUTH_PROMPT_RE.search(ANSI_RE.sub("", "".join(out[-20:]))):
                            auth_prompt.set()
                if not b:
                    break
            if parser and not is_err:
                for k, v in parser.flush():
                    push(k, v)

        ths = [threading.Thread(target=pump, args=(out_fd if use_pty else p.stdout.fileno(), False), daemon=True),
               threading.Thread(target=pump, args=(p.stderr.fileno(), True), daemon=True)]
        for th in ths:
            th.start()
        # Codex JSONL can be silent throughout inference. Only relax the stock
        # watchdog after a real turn event, never for startup or a custom limit.
        codex_default = (name == "codex" and isinstance(parser, CodexJson)
                         and idle_timeout == DEFAULT_CFG["idle_timeout"])
        warned_at = None
        deadline = time.monotonic() + timeout
        while True:
            if auth_prompt.is_set():
                status = "auth_required"
                kill(p)
                p.wait()
                break
            now = time.monotonic()
            rem_total = deadline - now
            if rem_total <= 0:
                status = "timeout"
                if name == "codex":
                    push("log", M(lang, "codex_total_timeout", sec=round(timeout, 1)))
                kill(p)
                p.wait()
                break
            step = min(0.2, rem_total)
            if idle_timeout and idle_timeout > 0:
                activity = last_activity[0]
                rem_idle = idle_timeout - (now - activity)
                if rem_idle > 0:
                    step = min(step, rem_idle)
                elif codex_default and parser.in_turn:
                    # One notice per silent period. It is not CLI activity and
                    # never resets the deadline, including after a resume/fork.
                    if warned_at != activity:
                        warned_at = activity
                        msg = M(lang, "codex_wait_note", sec=round(idle_timeout, 1), remaining=round(rem_total))
                        log.append(msg)
                        run.emit({"tool": name, "type": "log", "waiting": True, "data": msg})
                else:
                    status = "idle_timeout"
                    push("log", M(lang, "idle_timeout_note", sec=int(round(idle_timeout))))
                    kill(p)
                    p.wait()
                    break
            try:
                p.wait(timeout=max(0.01, step))
                break
            except subprocess.TimeoutExpired:
                if run.cancelled:
                    kill(p)
                    p.wait()
                    break
        for th, stream in zip(ths, (p.stdout, p.stderr)):
            th.join(5)
            if stream is not None and not th.is_alive():
                stream.close()
        if out_fd is not None:
            try:
                os.close(out_fd)
            except OSError:
                pass
        out_text, log_text = "".join(out), "".join(log)
        if run.cancelled:
            status = "canceled"
        elif status == "ok":
            had_err = bool(getattr(parser, "had_error", False))
            if p.returncode != 0:
                status = classify_failure(log_text, out_text) or f"exit {p.returncode}"
            elif not out_text.strip():
                cls = classify_failure(log_text, out_text, had_error=had_err)
                if cls:
                    status = cls
        return status, out_text, log_text, actual[0], sess[0]
    if not p:
        run.emit({"tool": name, "type": "log", "data": "".join(log)})
    return status, "".join(out), "".join(log), actual[0], sess[0]


def _finish_tool(run, name):
    """Mark one tool of a round as finished; when it was the last one, end the round (and start scoring if asked)."""
    with run.cond:
        run.pending.discard(name)
        if not run.pending and not run.finished_at:
            run.finished_at = time.time()
            run.events.append({"type": "end"})
            if run.judge and not run.cancelled:  # automatic scoring
                threading.Thread(target=start_judge, args=(run.id, run.judge_model, run.lang), daemon=True).start()
        run.cond.notify_all()


def run_tool(run, name, *args, **kwargs):
    """Thread entry for one tool of a round. exec_tool does the work; if it raises anywhere before its own
    bookkeeping, the tool is recorded as start_failed here so the round still ends. Without this the page
    would show the tool as running forever, automatic scoring would never start, and --idle-exit would
    never see the server as idle."""
    try:
        exec_tool(run, name, *args, **kwargs)
    except Exception as exc:
        with run.cond:
            unfinished = name in run.pending
        if unfinished:
            note = f"{type(exc).__name__}: {exc}\n"
            print(f"[{name}] failed before it could start: {note.strip()}", flush=True)
            try:  # OR IGNORE: keep the real result if exec_tool had already stored one
                q("INSERT OR IGNORE INTO outputs(run_id, tool, status, seconds, output, log, cmd) VALUES(?,?,?,?,?,?,?)",
                  (run.id, name, "start_failed", 0, "", note, ""))
            except sqlite3.Error:
                pass
            run.emit({"tool": name, "type": "log", "data": note})
            run.emit({"tool": name, "type": "done", "status": "start_failed", "seconds": 0})
        _finish_tool(run, name)


# ---------------- Scoring (anonymous review by Grok or another third-party model) ----------------
JUDGING = set()
JUDGE_KEYS = ("accuracy", "completeness", "clarity", "usefulness")
JUDGE_GRACE = 180  # extra seconds for a verdict that is still being written when judge_timeout is reached


def build_judge_prompt(question, earlier, answers, lang="en"):
    J = lambda key: loc(lang, "judge", key)
    lines = list(J("intro")) + [""]
    if earlier:
        lines.append(J("earlier_intro"))
        lines += [f"{i}. {x}" for i, x in enumerate(earlier, 1)]
        lines += [J("earlier_note"), ""]
    lines += [J("question_head"), question, ""]
    for lab, text in answers:
        t = text.strip()
        if len(t) > 12000:
            t = t[:12000] + MT(lang, "truncated")
        lines += [fmt(J("answer_head"), label=lab), t, ""]
    lines += list(J("criteria")) + ["", J("format_intro"), J("format_example"), J("format_note")]
    return "\n".join(lines)


def parse_judge(text):
    t = ANSI_RE.sub("", text or "")
    cands = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", t, re.S)
    depth, start = 0, None
    for i, ch in enumerate(t):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0:
                cands.append(t[start:i + 1])
    for c in sorted(cands, key=len, reverse=True):
        try:
            o = json.loads(c)
        except ValueError:
            continue
        if isinstance(o, dict) and isinstance(o.get("scores"), dict):
            return o
    return None


def strip_answer_word(label):
    """Strip the localized word for "Answer" from a label: 'Answer A' -> 'A'."""
    for w in parse_words("answer_word"):
        label = label.replace(w.upper(), "")
    return label.strip()


def norm_conflicts(o, mapping):
    """Clean up the judge's consensus and conflicts, and map the anonymous labels back to tool names."""
    def lab(k):
        k = strip_answer_word(str(k).strip().upper())
        return mapping.get(k)
    cons = [str(x).strip() for x in (o.get("consensus") or []) if str(x).strip()][:8] if isinstance(o.get("consensus"), list) else []
    out = []
    for c in (o.get("conflicts") or [])[:10] if isinstance(o.get("conflicts"), list) else []:
        if not isinstance(c, dict) or not str(c.get("topic") or "").strip():
            continue
        pos = {}
        for k, v in (c.get("positions") or {}).items() if isinstance(c.get("positions"), dict) else []:
            t = lab(k)
            if t:
                pos[t] = str(v or "").strip()
        kind = str(c.get("kind") or "").strip().lower()
        out.append({"topic": str(c["topic"]).strip(), "kind": kind if kind in ("fact", "advice", "emphasis") else "advice",
                    "positions": pos, "verdict": str(c.get("verdict") or "").strip()})
    return cons, out


def judgment(rid, lang="en"):
    j = q("SELECT * FROM judgments WHERE run_id=?", (rid,), one=True)
    if j:
        j["mapping"] = json.loads(j.get("mapping") or "{}")
        j["result"] = json.loads(j.get("result") or "{}")
        j["scores"] = q("SELECT tool, overall, detail, comment FROM judge_scores WHERE run_id=?", (rid,))
        for x in j["scores"]:
            x["detail"] = json.loads(x["detail"] or "{}")
        j["running"] = rid in JUDGING
        if j["status"] == "running" and not j["running"]:
            j["status"], j["reason"] = "error", M(lang, "judge_interrupted")
        j["elapsed"] = round(time.time() - (j.get("created_at") or time.time()), 1)
    return j


def start_judge(rid, model="", lang="en"):
    if rid in JUDGING:
        return M(lang, "judge_busy")
    cfg = load_cfg()
    jn = judge_tool(cfg)
    if not jn:
        return M(lang, "judge_none")
    spec = cfg["tools"][jn]
    label = spec.get("label") or jn
    exe = which(spec["cmd"][0])
    if not exe:
        return M(lang, "judge_missing", exe=spec['cmd'][0], label=label)
    run = q("SELECT * FROM runs WHERE id=?", (rid,), one=True)
    if not run:
        return M(lang, "run_missing")
    outs = [o for o in q("SELECT tool, output, status FROM outputs WHERE run_id=?", (rid,))
            if o["status"] == "ok" and (o["output"] or "").strip()]
    if len(outs) < 2:
        return M(lang, "judge_two")
    thread = run.get("thread") or rid
    earlier = [x["prompt"] for x in q("SELECT prompt FROM runs WHERE (id=? OR thread=?) AND created_at<? "
                                       "ORDER BY created_at", (thread, thread, run["created_at"]))]
    random.shuffle(outs)  # shuffle and anonymize to avoid position and brand bias
    labels = "ABCDEFGH"
    mapping = {labels[i]: o["tool"] for i, o in enumerate(outs)}
    prompt = build_judge_prompt(run["prompt"], earlier, [(labels[i], o["output"]) for i, o in enumerate(outs)], lang)
    metas = json.loads(run.get("attachments") or "[]")
    if metas:  # give the judge the attachment content too, to check the answers' understanding of it
        prompt = (MT(lang, "judge_attach_intro")
                  + attachment_block(metas, lang, budget=40000, per_file=20000, with_paths=False) + prompt)
    q("DELETE FROM judge_scores WHERE run_id=?", (rid,))
    q("INSERT OR REPLACE INTO judgments(run_id, judge, model, status, best, reason, mapping, result, raw, seconds, created_at) "
      "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (rid, jn, model, "running", "", "", json.dumps(mapping), "{}", "", 0, time.time()))
    JUDGING.add(rid)

    def work():
        t0 = time.time()
        base = list(spec["cmd"])
        if model and spec.get("model_flag"):
            i = base.index("{prompt}") if "{prompt}" in base else len(base)
            if i > 0 and base[i - 1].startswith("-"):
                i -= 1
            base[i:i] = [spec["model_flag"], model]
        if spec.get("judge_args"):  # e.g. claude --no-session-persistence: a scoring call is not kept as a session
            i = base.index("{prompt}") if "{prompt}" in base else len(base)
            if i > 0 and base[i - 1].startswith("-"):
                i -= 1
            base[i:i] = list(spec["judge_args"])
        cmd = [prompt if a == "{prompt}" else a for a in base]
        status, best, reason, result, raw = "error", "", "", {}, ""
        last = [0.0]

        def progress(text):  # save the output so far every 2 seconds so the page can show progress
            if time.time() - last[0] > 2:
                last[0] = time.time()
                shown = parsed_output(spec, text, lang)
                q("UPDATE judgments SET raw=?, seconds=? WHERE run_id=?", (shown[-20000:], round(time.time() - t0, 1), rid))

        try:
            sec = cfg.get("judge_timeout", DEFAULT_CFG["judge_timeout"])
            tmp = tempfile.mkdtemp(prefix="arena-judge-")
            try:  # a verdict that is being written when the limit is reached gets JUDGE_GRACE more seconds to finish
                rc, out, err = run_streaming(exe, cmd[1:], spec, tmp, sec, progress, grace=JUDGE_GRACE)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            out = parsed_output(spec, out, lang)
            raw = out + ("\n[stderr]\n" + err if err.strip() else "")
            o = parse_judge(out) if rc == 0 else None
            if rc is None:
                tail = ANSI_RE.sub("", raw).strip()[-300:] or M(lang, "judge_no_output")
                reason = M(lang, "judge_timeout_tail", label=label, sec=round(time.time() - t0), tail=tail)
            elif not o:
                reason = M(lang, "judge_exit", label=label, code=rc) if rc else M(lang, "judge_parse", label=label)
            else:
                rows = []
                for lab, tool in mapping.items():
                    sc = (o["scores"].get(lab) or next((o["scores"][f"{w} {lab}"] for w in parse_words("answer_word")
                                                         if f"{w} {lab}" in o["scores"]), None) or {})
                    try:
                        overall = float(sc.get("overall"))
                    except (TypeError, ValueError):
                        overall = None
                    detail = {k: sc.get(k) for k in JUDGE_KEYS if sc.get(k) is not None}
                    rows.append((rid, tool, overall, json.dumps(detail), str(sc.get("comment") or "")))
                b = str(o.get("best") or "").strip().upper()
                best = "tie" if b in {w.upper() for w in parse_words("tie")} | {"TIE"} else mapping.get(strip_answer_word(b), "")
                o["consensus_n"], o["conflicts_n"] = norm_conflicts(o, mapping)
                reason, result, status = str(o.get("reason") or ""), o, "ok"
                for row in rows:
                    q("INSERT OR REPLACE INTO judge_scores(run_id, tool, overall, detail, comment) VALUES(?,?,?,?,?)", row)
        except Exception as e:
            reason = str(e)
        q("UPDATE judgments SET status=?, best=?, reason=?, result=?, raw=?, seconds=? WHERE run_id=?",
          (status, best, reason, json.dumps(result, ensure_ascii=False), raw[-20000:], round(time.time() - t0, 1), rid))
        JUDGING.discard(rid)

    threading.Thread(target=work, daemon=True).start()
    return ""


def run_streaming(exe, args, spec, cwd, timeout, on_text, grace=0, quiet=30, stop_on_auth_prompt=False):
    """Run a CLI and call on_text(accumulated output) as it reads. Return (exit code or None on timeout, output, stderr).
    With `grace`, a command that is still writing when `timeout` is reached is not cut off mid-answer: it may
    go on for up to `grace` more seconds, for as long as new output keeps arriving at least every `quiet` seconds.
    A command that has printed nothing, or has gone silent, is stopped at `timeout` as before."""
    env = child_env()
    for k in spec.get("strip_env") or []:  # e.g. ANTHROPIC_API_KEY would override the subscription sign-in
        env.pop(k, None)
    use_pty = bool(spec.get("pty")) and os.name == "posix"
    buf, err, out_fd = [], [], None
    last_out = [0.0]  # when output last arrived
    auth_prompt = threading.Event()
    if use_pty:
        import pty, termios, fcntl, struct
        out_fd, slave = pty.openpty()
        attrs = termios.tcgetattr(slave)
        attrs[1] &= ~termios.OPOST
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 200, 400, 0, 0))
        env["TERM"] = "dumb"
        try:
            p = subprocess.Popen([exe] + args, stdout=slave, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                 cwd=cwd, env=env, start_new_session=True)
        finally:
            os.close(slave)
    else:
        p = subprocess.Popen([exe] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                             cwd=cwd, env=env, start_new_session=(os.name == "posix"))
        out_fd = p.stdout.fileno()
    ptx = PtyText() if use_pty else None

    def pump_out():
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        while True:
            try:
                b = os.read(out_fd, 4096)
            except OSError:
                b = b""
            t = dec.decode(b, final=not b)
            if ptx:
                t = ptx.feed(t) + ("" if b else ptx.flush())
            if t:
                buf.append(t)
                last_out[0] = time.time()
                on_text("".join(buf))
                if stop_on_auth_prompt and not auth_prompt.is_set() and INTERACTIVE_AUTH_PROMPT_RE.search(ANSI_RE.sub("", "".join(buf[-20:]))):
                    auth_prompt.set()
            if not b:
                break

    def pump_err():
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        err_fd = p.stderr.fileno()
        while True:
            try:
                b = os.read(err_fd, 4096)
            except OSError:
                b = b""
            t = dec.decode(b, final=not b)
            if t:
                err.append(t)
                if stop_on_auth_prompt and not auth_prompt.is_set() and INTERACTIVE_AUTH_PROMPT_RE.search(ANSI_RE.sub("", "".join(err[-20:]))):
                    auth_prompt.set()
            if not b:
                break

    ths = [threading.Thread(target=pump_out, daemon=True), threading.Thread(target=pump_err, daemon=True)]
    for th in ths:
        th.start()
    rc = None
    if stop_on_auth_prompt:
        deadline = time.time() + timeout
        while True:
            if auth_prompt.is_set():
                kill(p)
                p.wait()
                break
            rem = deadline - time.time()
            if rem <= 0:
                kill(p)
                p.wait()
                break
            try:
                rc = p.wait(timeout=min(0.2, max(0.01, rem)))
                break
            except subprocess.TimeoutExpired:
                pass
    else:
        try:
            rc = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            end = time.time() + grace
            while rc is None and time.time() < end and time.time() - last_out[0] < quiet:  # mid-answer: let it finish
                try:
                    rc = p.wait(timeout=min(0.5, quiet, max(0.01, end - time.time())))
                except subprocess.TimeoutExpired:
                    pass
            if rc is None:
                kill(p)
                p.wait()
    for th in ths:
        th.join(5)
    if use_pty:
        try:
            os.close(out_fd)
        except OSError:
            pass
    return rc, "".join(buf), "".join(err)


def start_run(prompt, tools, cwd, tag, models=None, efforts=None, parent=None, judge=False, judge_model="", lang="en",
              chat=False, attachments=None, share_peers=True, include_openai=True):
    cfg = load_cfg()
    on = enabled_tools(cfg)
    thread, parent_id, sessions, histories, prev = "", "", {}, {}, []
    if parent:  # follow-up: reuse the previous round's tools, models, effort and folder, and find each tool's session ID
        p = q("SELECT * FROM runs WHERE id=?", (parent,), one=True)
        if not p:
            raise ValueError(M(lang, "parent_missing"))
        thread, parent_id = p.get("thread") or p["id"], p["id"]
        tools = json.loads(p["tools"] or "[]")
        if not include_openai and "openai" in tools:
            tools = [t for t in tools if t != "openai" and t in on]
            if not tools:
                raise ValueError(M(lang, "need_openai"))
        q("UPDATE runs SET thread=? WHERE id=? AND (thread IS NULL OR thread='')", (thread, thread))
        models, efforts = json.loads(p.get("models") or "{}"), json.loads(p.get("efforts") or "{}")
        cwd, tag, chat = p.get("cwd") or None, p.get("tag") or "", bool(p.get("chat"))
        root = q("SELECT * FROM runs WHERE id=?", (thread,), one=True) or p
        workdir = p.get("workdir") or legacy_workdir(root)  # sessions live where the thread started
        for t in tools:
            rows = q("""SELECT r.prompt, o.output, o.session, o.status FROM runs r
                        LEFT JOIN outputs o ON o.run_id=r.id AND o.tool=?
                        WHERE r.id=? OR r.thread=? ORDER BY r.created_at""", (t, thread, thread))
            histories[t] = [(x["prompt"], x["output"] or "") for x in rows]
            ok = [x["session"] for x in rows if x["session"] and x["status"] == "ok"]
            sessions[t] = ok[-1] if ok else ""
        if share_peers:  # all successful answers from the round being followed up, with model names
            outs = q("SELECT tool, output, status, model, actual_model FROM outputs WHERE run_id=?", (parent_id,))
            for o in sorted(outs, key=lambda o: tools.index(o["tool"]) if o["tool"] in tools else 99):
                if o["status"] == "ok" and (o["output"] or "").strip() and o["tool"] in cfg["tools"]:
                    label = cfg["tools"][o["tool"]].get("label") or o["tool"].capitalize()
                    m = o.get("actual_model") or o.get("model") or ""
                    prev.append((o["tool"], MT(lang, "peer_label", label=label, model=m) if m else label,
                                 o["output"]))
    tools = [t for t in tools if t in on] or [t for t in on if cfg["tools"][t].get("default_on", True)]
    if not tools:
        raise ValueError(M(lang, "no_tools"))
    for rid0 in [k for k, r in RUNS.items() if r.finished_at and time.time() - r.finished_at > 1800]:
        RUNS.pop(rid0, None)  # remove from memory 30 minutes after finishing; replay from the database after that
    rid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    models = {t: str((models or {}).get(t) or "").strip() for t in tools}
    efforts = {t: e if re.fullmatch(r"[a-z]{1,12}", e := str((efforts or {}).get(t) or "").strip()) else ""
               for t in tools}
    for t in tools:  # gemini-4-neon-high already names its level: a separate --effort low would contradict it
        if model_sets_effort(models[t], cfg["tools"][t]):
            efforts[t] = ""
    run_cwd = workdir if parent else (cwd or workspace_dir(cfg))  # one folder per thread, so every tool can resume its session there
    if not os.path.isdir(run_cwd):  # e.g. a follow-up whose folder was deleted or renamed: say so once, before anything is started
        raise ValueError(M(lang, "no_dir", d=run_cwd))
    metas = claim_attachments(attachments, rid, lang) if attachments else []
    attach = attachment_block(metas, lang)
    api_attach = attachment_block(metas, lang, with_paths=False) if any(
        cfg["tools"][t].get("transport") == "openai_responses" for t in tools
    ) else ""
    attach_dir = str(ATTACH_DIR / rid) if metas else ""
    peers ={t: [(lab, out) for tt, lab, out in prev if tt != t] for t in tools}
    shared = any(peers.values())
    q("INSERT INTO runs(id, created_at, prompt, cwd, tag, tools, winner, models, efforts, thread, parent, chat, attachments, peers, "
      "workdir) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
      (rid, time.time(), prompt, cwd or "", tag, json.dumps(tools), "", json.dumps(models), json.dumps(efforts), thread or rid,
       parent_id, int(bool(chat)), json.dumps(metas, ensure_ascii=False), int(shared), run_cwd))
    run = Run(rid, tools)
    run.judge, run.judge_model, run.lang = bool(judge), str(judge_model or ""), lang
    RUNS[rid] = run
    for t in tools:
        spec = cfg["tools"][t]
        uses_openai = spec.get("transport") == "openai_responses"
        threading.Thread(target=run_tool, args=(run, t, spec, prompt, run_cwd, cfg.get("timeout", 600),
                                                 models[t], efforts[t], sessions.get(t, ""),
                                                 None if sessions.get(t) else histories.get(t), bool(chat),
                                                 peers.get(t), api_attach if uses_openai else attach,
                                                 attach_dir if not uses_openai else "", len(metas)),
                         kwargs={"idle_timeout": cfg.get("idle_timeout", DEFAULT_CFG["idle_timeout"])},
                         daemon=True).start()
    return rid, tools, models, efforts, shared


def run_detail(rid, with_turns=True, lang="en"):
    r = q("SELECT * FROM runs WHERE id=?", (rid,), one=True)
    if not r:
        return None
    r["tools"] = json.loads(r["tools"] or "[]")
    r["models"] = json.loads(r.get("models") or "{}")
    r["efforts"] = json.loads(r.get("efforts") or "{}")
    r["attachments"] = [{k: v for k, v in m.items() if k != "path"} for m in json.loads(r.get("attachments") or "[]")]
    r["outputs"] = q("SELECT * FROM outputs WHERE run_id=?", (rid,))
    r["ratings"] = q("SELECT tool, score, note FROM ratings WHERE run_id=?", (rid,))
    live = RUNS.get(rid)
    r["running"] = bool(live and not live.finished_at)
    r["judgment"] = judgment(rid, lang)
    r["auto_judge"] = bool(live and live.judge)
    if with_turns:
        root = r.get("thread") or rid
        ids = [x["id"] for x in q("SELECT id FROM runs WHERE id=? OR thread=? ORDER BY created_at", (root, root))]
        r["turns"] = [run_detail(i, False, lang) if i != rid else {k: v for k, v in r.items() if k != "turns"} for i in ids]
    return r


STATS_SQL = """
SELECT o.tool, {model_col} model, {effort_col} effort, COUNT(*) n, SUM(o.status='ok') ok,
  AVG(CASE WHEN o.status='ok' THEN o.seconds END) secs,
  AVG(CASE WHEN o.status='ok' THEN LENGTH(o.output) END) chars,
  AVG(r.score) score, COUNT(r.score) rated,
  SUM(runs.winner=o.tool) wins, SUM(runs.winner<>'' AND runs.winner IS NOT NULL) judged
FROM outputs o JOIN runs ON runs.id=o.run_id
LEFT JOIN ratings r ON r.run_id=o.run_id AND r.tool=o.tool AND r.score>0
WHERE (?='' OR runs.tag=?) GROUP BY o.tool{group_extra} ORDER BY o.tool, score DESC
"""


# ---------------- HTTP ----------------
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def _guard(self, u):
        self.lang = norm_lang(self.headers.get("X-Arena-Lang"))
        if self.headers.get("Host") not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            self._json({"error": "bad host"}, 403)  # guard against DNS rebinding
            return False
        if u.path == "/":
            return True
        tok = self.headers.get("X-Arena-Token") or parse_qs(u.query).get("token", [""])[0]
        if not secrets.compare_digest(tok, TOKEN):
            self._json({"error": M(self.lang, "bad_token")}, 403)
            return False
        global LAST_SEEN
        LAST_SEEN = time.time()
        return True

    def do_GET(self):
        u = urlparse(self.path)
        if not self._guard(u):
            return
        qs = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = u.path
        if p == "/":
            page_file = HERE / "arena.html"  # use arena.html from the same folder if present, so the interface can be edited separately
            src = page_file.read_text(encoding="utf-8") if page_file.exists() else PAGE
            ui = {c: LOCALES[c].get("ui", {}) for c in LANGS}
            langs = [{"code": c, **LOCALES[c].get("_meta", {})} for c in LANGS]
            js = lambda o: json.dumps(o, ensure_ascii=False).replace("</", "<\\/")
            body = (src.replace("__TOKEN__", TOKEN).replace("__I18N__", js(ui)).replace("__LANGS__", js(langs))).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif p.startswith("/api/judge/"):
            j = judgment(p.rsplit("/", 1)[1], self.lang)
            self._json(j) if j else self._json({"error": M(self.lang, "no_judgment")}, 404)
        elif p == "/api/doctor":
            self._json(doctor(self.lang))
        elif p == "/api/health":
            self._json({"tools": check_all_health(self.lang, force=qs.get("refresh") == "1")})
        elif p == "/api/prompts":
            self._json(list_prompts(self.lang))
        elif p == "/api/jobs":
            self._json(JOBS)
        elif p == "/api/ping":
            self._json({"ok": True})
        elif p == "/api/config":
            cfg = load_cfg()
            tags = [r["tag"] for r in q("SELECT DISTINCT tag FROM runs WHERE tag<>'' ORDER BY tag")]
            self._json({"tools": {k: {"color": v.get("color", "#888"), "label": v.get("label") or k.capitalize(),
                                      "models": MODEL_CACHE.get(k) or v.get("models", []),
                                      "dynamic": bool(v.get("models_cmd")),
                                      "continue_app": (v.get("continue_app") or "") if (v.get("continue_url") or v.get("continue_desktop") or v.get("continue_antigravity")) else "",
                                      "continue_terminal": bool(v.get("continue_terminal")),
                                      "continue_via_url": bool(v.get("continue_url")),
                                      "flag": bool(v.get("model_flag")), "default_label": tool_text(self.lang, k, v, "default_label") or loc(self.lang, "ui", "default"),
                                      "efforts": v.get("efforts", []) if v.get("effort_args") else [],
                                      "default_on": v.get("default_on", True),
                                      "ready": v.get("transport") != "openai_responses" or openai_ready()}
                                  for k, v in cfg["tools"].items()},
                        "order": enabled_tools(cfg), "judge": judge_tool(cfg), "judge_default": default_judge(cfg),
                        "judge_choices": judge_choices(cfg), "tags": tags,
                        "models_refreshing": bool(MODELS_PENDING or MODELS_LOCK.locked()),
                        "desktop_sync": {"available": any(v.get("continue_desktop") for v in cfg["tools"].values()),
                                         "on": bool(get_setting("desktop_sync", False)),
                                         "folder": Path(workspace_dir(cfg)).name},
                        "codex_desktop_open": {
                            "available": sys.platform == "darwin" and bool(
                                cfg["tools"].get("codex", {}).get("continue_url")),
                            "on": bool(get_setting("codex_desktop_open", False)),
                        },
                        "antigravity_desktop_sync": {
                            "available": bool(cfg["tools"].get("antigravity", {}).get("continue_antigravity")),
                            "on": bool(get_setting("antigravity_desktop_sync", False)),
                            "folder": Path(workspace_dir(cfg)).name,
                        }})
        elif p.startswith("/api/file/"):  # open an attachment's original file for a round
            parts = p.split("/")
            if len(parts) != 6:
                return self._json({"error": "not found"}, 404)
            rid, uid, name = parts[3], parts[4], urllib.parse.unquote(parts[5])
            meta_p = ATTACH_DIR / safe_name(rid) / safe_name(uid) / "_meta.json"
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
            except Exception:
                return self._json({"error": "not found"}, 404)
            fp = meta_p.parent / meta["name"]
            if not fp.is_file() or meta["name"] != name:
                return self._json({"error": "not found"}, 404)
            ctype = mimetypes.guess_type(meta["name"])[0] or "application/octet-stream"
            data = fp.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", "inline; filename*=UTF-8''" + urllib.parse.quote(meta["name"]))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "sandbox")
            self.end_headers()
            self.wfile.write(data)
        elif p.startswith("/api/stream/"):
            self._sse(p.rsplit("/", 1)[1])
        elif p.startswith("/api/run/"):
            d = run_detail(p.rsplit("/", 1)[1], True, self.lang)
            self._json(d) if d else self._json({"error": "not found"}, 404)
        elif p == "/api/history":
            kw, tag = qs.get("q", ""), qs.get("tag", "")
            try:
                limit = max(1, min(int(qs.get("limit") or 200), 500))
            except ValueError:
                limit = 200
            rows = q("""SELECT runs.id, created_at, prompt, tag, winner, tools, models, efforts, cwd, chat, attachments,
                 (SELECT group_concat(tool||' '||score, '，') FROM ratings r WHERE r.run_id=runs.id AND score>0) scores,
                 (SELECT COUNT(*) FROM runs c WHERE c.thread=runs.id) nturns,
                 (SELECT c.winner FROM runs c WHERE c.id=runs.id OR c.thread=runs.id ORDER BY c.created_at DESC LIMIT 1) last_winner,
                 (SELECT group_concat(tool||':'||status, '|') FROM outputs o WHERE o.run_id=
                    (SELECT c.id FROM runs c WHERE c.id=runs.id OR c.thread=runs.id ORDER BY c.created_at DESC LIMIT 1)) st
                 FROM runs WHERE (thread IS NULL OR thread='' OR thread=runs.id)
                   AND (prompt LIKE ? OR EXISTS(SELECT 1 FROM runs c WHERE c.thread=runs.id AND c.prompt LIKE ?))
                   AND (?='' OR tag=?) ORDER BY created_at DESC LIMIT ?""",
                     (f"%{kw}%", f"%{kw}%", tag, tag, limit))
            for r in rows:
                r["attachments"] = [{k: v for k, v in m.items() if k != "path"} for m in json.loads(r.get("attachments") or "[]")]
            self._json({"runs": rows})
        elif p == "/api/stats":
            tag = qs.get("tag", "")
            total = q("SELECT COUNT(*) n, SUM(winner<>'') judged FROM runs WHERE (?='' OR tag=?)", (tag, tag), one=True)
            by_model = qs.get("by") == "model"
            sql = STATS_SQL.format(model_col="COALESCE(o.model,'')" if by_model else "''",
                                   effort_col="COALESCE(o.effort,'')" if by_model else "''",
                                   group_extra=", model, effort" if by_model else "")
            jrows = q("""SELECT s.tool, AVG(s.overall) avg, COUNT(s.overall) n, SUM(j.best=s.tool) best
                         FROM judge_scores s JOIN judgments j ON j.run_id=s.run_id JOIN runs ON runs.id=s.run_id
                         WHERE j.status='ok' AND (?='' OR runs.tag=?) GROUP BY s.tool ORDER BY avg DESC""", (tag, tag))
            agree = q("""SELECT COUNT(*) total, SUM(runs.winner=j.best) agree FROM runs JOIN judgments j ON j.run_id=runs.id
                         WHERE j.status='ok' AND j.best<>'' AND runs.winner<>'' AND (?='' OR runs.tag=?)""", (tag, tag), one=True)
            self._json({"tools": q(sql, (tag, tag)), "total": total, "judge": jrows, "agree": agree})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        if not self._guard(u):
            return
        p = u.path
        if p == "/api/upload":  # raw byte upload; the file name is in X-File-Name (URL-encoded)
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_UPLOAD_MB * 1024 * 1024:
                return self._json({"error": M(self.lang, "too_big", mb=MAX_UPLOAD_MB)}, 413)
            name = urllib.parse.unquote(self.headers.get("X-File-Name") or "file")
            return self._json(save_upload(name, self.rfile, n))
        try:
            b = self._body()
        except ValueError:
            return self._json({"error": "bad json"}, 400)
        if not isinstance(b, dict):  # every endpoint below reads fields with b.get
            return self._json({"error": "bad json"}, 400)
        if p == "/api/settings":
            keys = ("desktop_sync", "codex_desktop_open", "antigravity_desktop_sync")
            for key in keys:
                if key in b:
                    set_setting(key, bool(b[key]))
            if "antigravity_desktop_sync" in b:
                with HEALTH_LOCK:
                    HEALTH_CACHE.pop("antigravity", None)
            if "judge_tool" in b:  # the scoring model; must be one of the tools that can score
                cfg = load_cfg()
                want = str(b["judge_tool"] or "")
                if want and want not in judge_choices(cfg):
                    return self._json({"error": M(self.lang, "judge_none")}, 400)
                set_setting("judge_tool", want)
            res = {key: bool(get_setting(key, False)) for key in keys}
            res["judge_tool"] = judge_tool(load_cfg())
            return self._json(res)
        if p == "/api/continue":
            try:
                ok, message, command = continue_session(str(b.get("run") or ""), str(b.get("tool") or ""),
                                                        str(b.get("action") or "app"), self.lang)
            except (OSError, subprocess.TimeoutExpired) as exc:  # e.g. `open` timed out: answer with the reason, not a dropped connection
                ok, command = False, ""
                message = M(self.lang, "continue_fail", app=str(b.get("tool") or ""), out=str(exc))
            return self._json({"ok": ok, "message": message, "command": command, "error": "" if ok else message},
                              200 if ok else 400)
        if p == "/api/prompts":
            try:
                return self._json(save_prompt(b))
            except ValueError:
                return self._json({"error": M(self.lang, "empty_prompt")}, 400)
        if p.startswith("/api/prompts/"):
            act, pid = (p.split("/")[3:5] + ["", ""])[:2]
            if act == "delete":
                q("DELETE FROM prompts WHERE id=?", (pid,))
            elif act == "use":
                q("UPDATE prompts SET uses=uses+1, last_used=? WHERE id=?", (time.time(), pid))
            elif act == "restore":
                return self._json({"restored": ensure_seeds(restore=True)})
            elif act == "pin":
                q("UPDATE prompts SET pinned=? WHERE id=?", (int(bool(b.get("pinned"))), pid))
            else:
                return self._json({"error": "not found"}, 404)
            return self._json({"ok": True})
        if p == "/api/run":
            prompt = (b.get("prompt") or "").strip()
            if not prompt:
                return self._json({"error": M(self.lang, "empty_prompt")}, 400)
            jflag, jmodel, chat = bool(b.get("judge")), str(b.get("judge_model") or ""), bool(b.get("chat"))
            att = b.get("attachments") if isinstance(b.get("attachments"), list) else []
            if b.get("copy_attachments_from"):
                att = att + copy_attachments(str(b["copy_attachments_from"]))
            if b.get("parent"):
                try:
                    rid, tools, models, efforts, shared = start_run(
                        prompt, [], None, "", parent=str(b["parent"]), judge=jflag, judge_model=jmodel, lang=self.lang,
                        attachments=att, share_peers=b.get("share_peers", True) is not False,
                        include_openai=b.get("include_openai", True) is not False)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                return self._json({"id": rid, "tools": tools, "models": models, "efforts": efforts, "parent": b["parent"],
                                   "peers": int(shared)})
            cwd = os.path.expanduser(b.get("cwd") or "").strip() or None
            if cwd and not os.path.isdir(cwd):
                return self._json({"error": M(self.lang, "no_dir", d=cwd)}, 400)
            models = b.get("models") if isinstance(b.get("models"), dict) else {}
            efforts = b.get("efforts") if isinstance(b.get("efforts"), dict) else {}
            try:
                rid, tools, models, efforts, _ = start_run(prompt, b.get("tools") or [], cwd, (b.get("tag") or "").strip(),
                                                        models, efforts, judge=jflag, judge_model=jmodel, lang=self.lang,
                                                        chat=chat, attachments=att)
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
            row = q("SELECT attachments FROM runs WHERE id=?", (rid,), one=True) or {}
            self._json({"id": rid, "tools": tools, "models": models, "efforts": efforts, "tag": b.get("tag") or "",
                        "chat": chat, "attachments": [{k: v for k, v in m.items() if k != "path"}
                                                      for m in json.loads(row.get("attachments") or "[]")]})
        elif p.startswith("/api/cancel/"):
            run = RUNS.get(p.rsplit("/", 1)[1])
            if run:
                run.cancelled = True
                for pr in run.procs.values():
                    if pr.poll() is None:
                        kill(pr)
            self._json({"ok": True})
        elif p.startswith("/api/judge/"):
            err = start_judge(p.rsplit("/", 1)[1], str(b.get("model") or ""), self.lang)
            self._json({"error": err}, 400) if err else self._json({"ok": True})
        elif p.startswith("/api/install/"):
            err = start_install(p.rsplit("/", 1)[1], self.lang)
            self._json({"error": err}, 400) if err else self._json({"ok": True})
        elif p.startswith("/api/login/"):
            err = open_login(p.rsplit("/", 1)[1], self.lang)
            self._json({"error": err}, 400) if err else self._json({"ok": True})
        elif p == "/api/shutdown":
            self._json({"ok": True})
            threading.Thread(target=shutdown, daemon=True).start()
        elif p == "/api/rate":
            rid, tool = str(b.get("run_id") or ""), str(b.get("tool") or "")
            try:
                score = int(b.get("score") or 0)
            except (TypeError, ValueError):
                score = None
            if not rid or not tool or score is None:
                return self._json({"error": "run_id, tool and a whole-number score are required"}, 400)
            q("INSERT OR REPLACE INTO ratings VALUES(?,?,?,?)", (rid, tool, score, str(b.get("note") or "")))
            self._json({"ok": True})
        elif p == "/api/winner":
            rid = str(b.get("run_id") or "")
            if not rid:
                return self._json({"error": "run_id is required"}, 400)
            q("UPDATE runs SET winner=? WHERE id=?", (str(b.get("winner") or ""), rid))
            self._json({"ok": True})
        elif p.startswith("/api/delete/"):  # deleting the first question deletes the whole conversation
            rid = p.rsplit("/", 1)[1]
            for x in q("SELECT id FROM runs WHERE id=? OR thread=?", (rid, rid)):
                shutil.rmtree(ATTACH_DIR / safe_name(x["id"]), ignore_errors=True)
                for t in ("outputs", "ratings", "judgments", "judge_scores"):
                    q(f"DELETE FROM {t} WHERE run_id=?", (x["id"],))
                q("DELETE FROM runs WHERE id=?", (x["id"],))
            self._json({"ok": True})
        else:
            self._json({"error": "not found"}, 404)

    def _sse(self, rid):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        send = lambda ev: self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
        try:
            run = RUNS.get(rid)
            if not run:  # no longer in memory: replay from the database
                for o in q("SELECT * FROM outputs WHERE run_id=?", (rid,)):
                    send({"tool": o["tool"], "type": "start", "cmd": o["cmd"], "model": o.get("model") or "",
                          "effort": o.get("effort") or ""})
                    if o.get("actual_model"):  # noqa
                        send({"tool": o["tool"], "type": "meta", "model": o["actual_model"]})
                    send({"tool": o["tool"], "type": "out", "data": o["output"]})
                    send({"tool": o["tool"], "type": "log", "data": o["log"]})
                    send({"tool": o["tool"], "type": "done", "status": o["status"], "seconds": o["seconds"]})
                send({"type": "end"})
                self.wfile.flush()
                return
            i = 0
            while True:
                with run.cond:
                    if i >= len(run.events):
                        run.cond.wait(15)
                    batch = run.events[i:]
                    i += len(batch)
                if not batch:
                    self.wfile.write(b": ping\n\n")
                for ev in batch:
                    send(ev)
                self.wfile.flush()
                if any(ev.get("type") == "end" for ev in batch):
                    return
        except (BrokenPipeError, ConnectionResetError):
            return


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI Arena</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 32 32%22%3E%3Cdefs%3E%3ClinearGradient id=%22ag%22 x1=%220%22 y1=%220%22 x2=%221%22 y2=%221%22%3E%3Cstop offset=%220%22 stop-color=%22%234C8DFF%22/%3E%3Cstop offset=%22.55%22 stop-color=%22%236D6AF7%22/%3E%3Cstop offset=%221%22 stop-color=%22%23A47CF2%22/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width=%2232%22 height=%2232%22 rx=%229%22 fill=%22url%28%23ag%29%22/%3E%3Crect x=%228%22 y=%2210%22 width=%224%22 height=%2214%22 rx=%222%22 fill=%22%23fff%22/%3E%3Crect x=%2214%22 y=%2215%22 width=%224%22 height=%229%22 rx=%222%22 fill=%22%23fff%22 fill-opacity=%22.88%22/%3E%3Crect x=%2220%22 y=%2212.5%22 width=%224%22 height=%2211.5%22 rx=%222%22 fill=%22%23fff%22 fill-opacity=%22.76%22/%3E%3Ccircle cx=%2224.6%22 cy=%227.4%22 r=%221.7%22 fill=%22%23fff%22/%3E%3C/svg%3E">
<!-- marked 12.0.2 (MIT) and DOMPurify 3.1.6 (Apache-2.0/MPL-2.0) are inlined so formatting works offline -->
<script>/**
 * marked v12.0.2 - a markdown parser
 * Copyright (c) 2011-2024, Christopher Jeffrey. (MIT Licensed)
 * https://github.com/markedjs/marked
 */
!function(e,t){"object"==typeof exports&&"undefined"!=typeof module?t(exports):"function"==typeof define&&define.amd?define(["exports"],t):t((e="undefined"!=typeof globalThis?globalThis:e||self).marked={})}(this,(function(e){"use strict";function t(){return{async:!1,breaks:!1,extensions:null,gfm:!0,hooks:null,pedantic:!1,renderer:null,silent:!1,tokenizer:null,walkTokens:null}}function n(t){e.defaults=t}e.defaults={async:!1,breaks:!1,extensions:null,gfm:!0,hooks:null,pedantic:!1,renderer:null,silent:!1,tokenizer:null,walkTokens:null};const s=/[&<>"']/,r=new RegExp(s.source,"g"),i=/[<>"']|&(?!(#\d{1,7}|#[Xx][a-fA-F0-9]{1,6}|\w+);)/,l=new RegExp(i.source,"g"),o={"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"},a=e=>o[e];function c(e,t){if(t){if(s.test(e))return e.replace(r,a)}else if(i.test(e))return e.replace(l,a);return e}const h=/&(#(?:\d+)|(?:#x[0-9A-Fa-f]+)|(?:\w+));?/gi;function p(e){return e.replace(h,((e,t)=>"colon"===(t=t.toLowerCase())?":":"#"===t.charAt(0)?"x"===t.charAt(1)?String.fromCharCode(parseInt(t.substring(2),16)):String.fromCharCode(+t.substring(1)):""))}const u=/(^|[^\[])\^/g;function k(e,t){let n="string"==typeof e?e:e.source;t=t||"";const s={replace:(e,t)=>{let r="string"==typeof t?t:t.source;return r=r.replace(u,"$1"),n=n.replace(e,r),s},getRegex:()=>new RegExp(n,t)};return s}function g(e){try{e=encodeURI(e).replace(/%25/g,"%")}catch(e){return null}return e}const f={exec:()=>null};function d(e,t){const n=e.replace(/\|/g,((e,t,n)=>{let s=!1,r=t;for(;--r>=0&&"\\"===n[r];)s=!s;return s?"|":" |"})).split(/ \|/);let s=0;if(n[0].trim()||n.shift(),n.length>0&&!n[n.length-1].trim()&&n.pop(),t)if(n.length>t)n.splice(t);else for(;n.length<t;)n.push("");for(;s<n.length;s++)n[s]=n[s].trim().replace(/\\\|/g,"|");return n}function x(e,t,n){const s=e.length;if(0===s)return"";let r=0;for(;r<s;){const i=e.charAt(s-r-1);if(i!==t||n){if(i===t||!n)break;r++}else r++}return e.slice(0,s-r)}function b(e,t,n,s){const r=t.href,i=t.title?c(t.title):null,l=e[1].replace(/\\([\[\]])/g,"$1");if("!"!==e[0].charAt(0)){s.state.inLink=!0;const e={type:"link",raw:n,href:r,title:i,text:l,tokens:s.inlineTokens(l)};return s.state.inLink=!1,e}return{type:"image",raw:n,href:r,title:i,text:c(l)}}class w{options;rules;lexer;constructor(t){this.options=t||e.defaults}space(e){const t=this.rules.block.newline.exec(e);if(t&&t[0].length>0)return{type:"space",raw:t[0]}}code(e){const t=this.rules.block.code.exec(e);if(t){const e=t[0].replace(/^ {1,4}/gm,"");return{type:"code",raw:t[0],codeBlockStyle:"indented",text:this.options.pedantic?e:x(e,"\n")}}}fences(e){const t=this.rules.block.fences.exec(e);if(t){const e=t[0],n=function(e,t){const n=e.match(/^(\s+)(?:```)/);if(null===n)return t;const s=n[1];return t.split("\n").map((e=>{const t=e.match(/^\s+/);if(null===t)return e;const[n]=t;return n.length>=s.length?e.slice(s.length):e})).join("\n")}(e,t[3]||"");return{type:"code",raw:e,lang:t[2]?t[2].trim().replace(this.rules.inline.anyPunctuation,"$1"):t[2],text:n}}}heading(e){const t=this.rules.block.heading.exec(e);if(t){let e=t[2].trim();if(/#$/.test(e)){const t=x(e,"#");this.options.pedantic?e=t.trim():t&&!/ $/.test(t)||(e=t.trim())}return{type:"heading",raw:t[0],depth:t[1].length,text:e,tokens:this.lexer.inline(e)}}}hr(e){const t=this.rules.block.hr.exec(e);if(t)return{type:"hr",raw:t[0]}}blockquote(e){const t=this.rules.block.blockquote.exec(e);if(t){let e=t[0].replace(/\n {0,3}((?:=+|-+) *)(?=\n|$)/g,"\n    $1");e=x(e.replace(/^ *>[ \t]?/gm,""),"\n");const n=this.lexer.state.top;this.lexer.state.top=!0;const s=this.lexer.blockTokens(e);return this.lexer.state.top=n,{type:"blockquote",raw:t[0],tokens:s,text:e}}}list(e){let t=this.rules.block.list.exec(e);if(t){let n=t[1].trim();const s=n.length>1,r={type:"list",raw:"",ordered:s,start:s?+n.slice(0,-1):"",loose:!1,items:[]};n=s?`\\d{1,9}\\${n.slice(-1)}`:`\\${n}`,this.options.pedantic&&(n=s?n:"[*+-]");const i=new RegExp(`^( {0,3}${n})((?:[\t ][^\\n]*)?(?:\\n|$))`);let l="",o="",a=!1;for(;e;){let n=!1;if(!(t=i.exec(e)))break;if(this.rules.block.hr.test(e))break;l=t[0],e=e.substring(l.length);let s=t[2].split("\n",1)[0].replace(/^\t+/,(e=>" ".repeat(3*e.length))),c=e.split("\n",1)[0],h=0;this.options.pedantic?(h=2,o=s.trimStart()):(h=t[2].search(/[^ ]/),h=h>4?1:h,o=s.slice(h),h+=t[1].length);let p=!1;if(!s&&/^ *$/.test(c)&&(l+=c+"\n",e=e.substring(c.length+1),n=!0),!n){const t=new RegExp(`^ {0,${Math.min(3,h-1)}}(?:[*+-]|\\d{1,9}[.)])((?:[ \t][^\\n]*)?(?:\\n|$))`),n=new RegExp(`^ {0,${Math.min(3,h-1)}}((?:- *){3,}|(?:_ *){3,}|(?:\\* *){3,})(?:\\n+|$)`),r=new RegExp(`^ {0,${Math.min(3,h-1)}}(?:\`\`\`|~~~)`),i=new RegExp(`^ {0,${Math.min(3,h-1)}}#`);for(;e;){const a=e.split("\n",1)[0];if(c=a,this.options.pedantic&&(c=c.replace(/^ {1,4}(?=( {4})*[^ ])/g,"  ")),r.test(c))break;if(i.test(c))break;if(t.test(c))break;if(n.test(e))break;if(c.search(/[^ ]/)>=h||!c.trim())o+="\n"+c.slice(h);else{if(p)break;if(s.search(/[^ ]/)>=4)break;if(r.test(s))break;if(i.test(s))break;if(n.test(s))break;o+="\n"+c}p||c.trim()||(p=!0),l+=a+"\n",e=e.substring(a.length+1),s=c.slice(h)}}r.loose||(a?r.loose=!0:/\n *\n *$/.test(l)&&(a=!0));let u,k=null;this.options.gfm&&(k=/^\[[ xX]\] /.exec(o),k&&(u="[ ] "!==k[0],o=o.replace(/^\[[ xX]\] +/,""))),r.items.push({type:"list_item",raw:l,task:!!k,checked:u,loose:!1,text:o,tokens:[]}),r.raw+=l}r.items[r.items.length-1].raw=l.trimEnd(),r.items[r.items.length-1].text=o.trimEnd(),r.raw=r.raw.trimEnd();for(let e=0;e<r.items.length;e++)if(this.lexer.state.top=!1,r.items[e].tokens=this.lexer.blockTokens(r.items[e].text,[]),!r.loose){const t=r.items[e].tokens.filter((e=>"space"===e.type)),n=t.length>0&&t.some((e=>/\n.*\n/.test(e.raw)));r.loose=n}if(r.loose)for(let e=0;e<r.items.length;e++)r.items[e].loose=!0;return r}}html(e){const t=this.rules.block.html.exec(e);if(t){return{type:"html",block:!0,raw:t[0],pre:"pre"===t[1]||"script"===t[1]||"style"===t[1],text:t[0]}}}def(e){const t=this.rules.block.def.exec(e);if(t){const e=t[1].toLowerCase().replace(/\s+/g," "),n=t[2]?t[2].replace(/^<(.*)>$/,"$1").replace(this.rules.inline.anyPunctuation,"$1"):"",s=t[3]?t[3].substring(1,t[3].length-1).replace(this.rules.inline.anyPunctuation,"$1"):t[3];return{type:"def",tag:e,raw:t[0],href:n,title:s}}}table(e){const t=this.rules.block.table.exec(e);if(!t)return;if(!/[:|]/.test(t[2]))return;const n=d(t[1]),s=t[2].replace(/^\||\| *$/g,"").split("|"),r=t[3]&&t[3].trim()?t[3].replace(/\n[ \t]*$/,"").split("\n"):[],i={type:"table",raw:t[0],header:[],align:[],rows:[]};if(n.length===s.length){for(const e of s)/^ *-+: *$/.test(e)?i.align.push("right"):/^ *:-+: *$/.test(e)?i.align.push("center"):/^ *:-+ *$/.test(e)?i.align.push("left"):i.align.push(null);for(const e of n)i.header.push({text:e,tokens:this.lexer.inline(e)});for(const e of r)i.rows.push(d(e,i.header.length).map((e=>({text:e,tokens:this.lexer.inline(e)}))));return i}}lheading(e){const t=this.rules.block.lheading.exec(e);if(t)return{type:"heading",raw:t[0],depth:"="===t[2].charAt(0)?1:2,text:t[1],tokens:this.lexer.inline(t[1])}}paragraph(e){const t=this.rules.block.paragraph.exec(e);if(t){const e="\n"===t[1].charAt(t[1].length-1)?t[1].slice(0,-1):t[1];return{type:"paragraph",raw:t[0],text:e,tokens:this.lexer.inline(e)}}}text(e){const t=this.rules.block.text.exec(e);if(t)return{type:"text",raw:t[0],text:t[0],tokens:this.lexer.inline(t[0])}}escape(e){const t=this.rules.inline.escape.exec(e);if(t)return{type:"escape",raw:t[0],text:c(t[1])}}tag(e){const t=this.rules.inline.tag.exec(e);if(t)return!this.lexer.state.inLink&&/^<a /i.test(t[0])?this.lexer.state.inLink=!0:this.lexer.state.inLink&&/^<\/a>/i.test(t[0])&&(this.lexer.state.inLink=!1),!this.lexer.state.inRawBlock&&/^<(pre|code|kbd|script)(\s|>)/i.test(t[0])?this.lexer.state.inRawBlock=!0:this.lexer.state.inRawBlock&&/^<\/(pre|code|kbd|script)(\s|>)/i.test(t[0])&&(this.lexer.state.inRawBlock=!1),{type:"html",raw:t[0],inLink:this.lexer.state.inLink,inRawBlock:this.lexer.state.inRawBlock,block:!1,text:t[0]}}link(e){const t=this.rules.inline.link.exec(e);if(t){const e=t[2].trim();if(!this.options.pedantic&&/^</.test(e)){if(!/>$/.test(e))return;const t=x(e.slice(0,-1),"\\");if((e.length-t.length)%2==0)return}else{const e=function(e,t){if(-1===e.indexOf(t[1]))return-1;let n=0;for(let s=0;s<e.length;s++)if("\\"===e[s])s++;else if(e[s]===t[0])n++;else if(e[s]===t[1]&&(n--,n<0))return s;return-1}(t[2],"()");if(e>-1){const n=(0===t[0].indexOf("!")?5:4)+t[1].length+e;t[2]=t[2].substring(0,e),t[0]=t[0].substring(0,n).trim(),t[3]=""}}let n=t[2],s="";if(this.options.pedantic){const e=/^([^'"]*[^\s])\s+(['"])(.*)\2/.exec(n);e&&(n=e[1],s=e[3])}else s=t[3]?t[3].slice(1,-1):"";return n=n.trim(),/^</.test(n)&&(n=this.options.pedantic&&!/>$/.test(e)?n.slice(1):n.slice(1,-1)),b(t,{href:n?n.replace(this.rules.inline.anyPunctuation,"$1"):n,title:s?s.replace(this.rules.inline.anyPunctuation,"$1"):s},t[0],this.lexer)}}reflink(e,t){let n;if((n=this.rules.inline.reflink.exec(e))||(n=this.rules.inline.nolink.exec(e))){const e=t[(n[2]||n[1]).replace(/\s+/g," ").toLowerCase()];if(!e){const e=n[0].charAt(0);return{type:"text",raw:e,text:e}}return b(n,e,n[0],this.lexer)}}emStrong(e,t,n=""){let s=this.rules.inline.emStrongLDelim.exec(e);if(!s)return;if(s[3]&&n.match(/[\p{L}\p{N}]/u))return;if(!(s[1]||s[2]||"")||!n||this.rules.inline.punctuation.exec(n)){const n=[...s[0]].length-1;let r,i,l=n,o=0;const a="*"===s[0][0]?this.rules.inline.emStrongRDelimAst:this.rules.inline.emStrongRDelimUnd;for(a.lastIndex=0,t=t.slice(-1*e.length+n);null!=(s=a.exec(t));){if(r=s[1]||s[2]||s[3]||s[4]||s[5]||s[6],!r)continue;if(i=[...r].length,s[3]||s[4]){l+=i;continue}if((s[5]||s[6])&&n%3&&!((n+i)%3)){o+=i;continue}if(l-=i,l>0)continue;i=Math.min(i,i+l+o);const t=[...s[0]][0].length,a=e.slice(0,n+s.index+t+i);if(Math.min(n,i)%2){const e=a.slice(1,-1);return{type:"em",raw:a,text:e,tokens:this.lexer.inlineTokens(e)}}const c=a.slice(2,-2);return{type:"strong",raw:a,text:c,tokens:this.lexer.inlineTokens(c)}}}}codespan(e){const t=this.rules.inline.code.exec(e);if(t){let e=t[2].replace(/\n/g," ");const n=/[^ ]/.test(e),s=/^ /.test(e)&&/ $/.test(e);return n&&s&&(e=e.substring(1,e.length-1)),e=c(e,!0),{type:"codespan",raw:t[0],text:e}}}br(e){const t=this.rules.inline.br.exec(e);if(t)return{type:"br",raw:t[0]}}del(e){const t=this.rules.inline.del.exec(e);if(t)return{type:"del",raw:t[0],text:t[2],tokens:this.lexer.inlineTokens(t[2])}}autolink(e){const t=this.rules.inline.autolink.exec(e);if(t){let e,n;return"@"===t[2]?(e=c(t[1]),n="mailto:"+e):(e=c(t[1]),n=e),{type:"link",raw:t[0],text:e,href:n,tokens:[{type:"text",raw:e,text:e}]}}}url(e){let t;if(t=this.rules.inline.url.exec(e)){let e,n;if("@"===t[2])e=c(t[0]),n="mailto:"+e;else{let s;do{s=t[0],t[0]=this.rules.inline._backpedal.exec(t[0])?.[0]??""}while(s!==t[0]);e=c(t[0]),n="www."===t[1]?"http://"+t[0]:t[0]}return{type:"link",raw:t[0],text:e,href:n,tokens:[{type:"text",raw:e,text:e}]}}}inlineText(e){const t=this.rules.inline.text.exec(e);if(t){let e;return e=this.lexer.state.inRawBlock?t[0]:c(t[0]),{type:"text",raw:t[0],text:e}}}}const m=/^ {0,3}((?:-[\t ]*){3,}|(?:_[ \t]*){3,}|(?:\*[ \t]*){3,})(?:\n+|$)/,y=/(?:[*+-]|\d{1,9}[.)])/,$=k(/^(?!bull |blockCode|fences|blockquote|heading|html)((?:.|\n(?!\s*?\n|bull |blockCode|fences|blockquote|heading|html))+?)\n {0,3}(=+|-+) *(?:\n+|$)/).replace(/bull/g,y).replace(/blockCode/g,/ {4}/).replace(/fences/g,/ {0,3}(?:`{3,}|~{3,})/).replace(/blockquote/g,/ {0,3}>/).replace(/heading/g,/ {0,3}#{1,6}/).replace(/html/g,/ {0,3}<[^\n>]+>\n/).getRegex(),z=/^([^\n]+(?:\n(?!hr|heading|lheading|blockquote|fences|list|html|table| +\n)[^\n]+)*)/,T=/(?!\s*\])(?:\\.|[^\[\]\\])+/,R=k(/^ {0,3}\[(label)\]: *(?:\n *)?([^<\s][^\s]*|<.*?>)(?:(?: +(?:\n *)?| *\n *)(title))? *(?:\n+|$)/).replace("label",T).replace("title",/(?:"(?:\\"?|[^"\\])*"|'[^'\n]*(?:\n[^'\n]+)*\n?'|\([^()]*\))/).getRegex(),_=k(/^( {0,3}bull)([ \t][^\n]+?)?(?:\n|$)/).replace(/bull/g,y).getRegex(),A="address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|menuitem|meta|nav|noframes|ol|optgroup|option|p|param|search|section|summary|table|tbody|td|tfoot|th|thead|title|tr|track|ul",S=/<!--(?:-?>|[\s\S]*?(?:-->|$))/,I=k("^ {0,3}(?:<(script|pre|style|textarea)[\\s>][\\s\\S]*?(?:</\\1>[^\\n]*\\n+|$)|comment[^\\n]*(\\n+|$)|<\\?[\\s\\S]*?(?:\\?>\\n*|$)|<![A-Z][\\s\\S]*?(?:>\\n*|$)|<!\\[CDATA\\[[\\s\\S]*?(?:\\]\\]>\\n*|$)|</?(tag)(?: +|\\n|/?>)[\\s\\S]*?(?:(?:\\n *)+\\n|$)|<(?!script|pre|style|textarea)([a-z][\\w-]*)(?:attribute)*? */?>(?=[ \\t]*(?:\\n|$))[\\s\\S]*?(?:(?:\\n *)+\\n|$)|</(?!script|pre|style|textarea)[a-z][\\w-]*\\s*>(?=[ \\t]*(?:\\n|$))[\\s\\S]*?(?:(?:\\n *)+\\n|$))","i").replace("comment",S).replace("tag",A).replace("attribute",/ +[a-zA-Z:_][\w.:-]*(?: *= *"[^"\n]*"| *= *'[^'\n]*'| *= *[^\s"'=<>`]+)?/).getRegex(),E=k(z).replace("hr",m).replace("heading"," {0,3}#{1,6}(?:\\s|$)").replace("|lheading","").replace("|table","").replace("blockquote"," {0,3}>").replace("fences"," {0,3}(?:`{3,}(?=[^`\\n]*\\n)|~{3,})[^\\n]*\\n").replace("list"," {0,3}(?:[*+-]|1[.)]) ").replace("html","</?(?:tag)(?: +|\\n|/?>)|<(?:script|pre|style|textarea|!--)").replace("tag",A).getRegex(),q={blockquote:k(/^( {0,3}> ?(paragraph|[^\n]*)(?:\n|$))+/).replace("paragraph",E).getRegex(),code:/^( {4}[^\n]+(?:\n(?: *(?:\n|$))*)?)+/,def:R,fences:/^ {0,3}(`{3,}(?=[^`\n]*(?:\n|$))|~{3,})([^\n]*)(?:\n|$)(?:|([\s\S]*?)(?:\n|$))(?: {0,3}\1[~`]* *(?=\n|$)|$)/,heading:/^ {0,3}(#{1,6})(?=\s|$)(.*)(?:\n+|$)/,hr:m,html:I,lheading:$,list:_,newline:/^(?: *(?:\n|$))+/,paragraph:E,table:f,text:/^[^\n]+/},Z=k("^ *([^\\n ].*)\\n {0,3}((?:\\| *)?:?-+:? *(?:\\| *:?-+:? *)*(?:\\| *)?)(?:\\n((?:(?! *\\n|hr|heading|blockquote|code|fences|list|html).*(?:\\n|$))*)\\n*|$)").replace("hr",m).replace("heading"," {0,3}#{1,6}(?:\\s|$)").replace("blockquote"," {0,3}>").replace("code"," {4}[^\\n]").replace("fences"," {0,3}(?:`{3,}(?=[^`\\n]*\\n)|~{3,})[^\\n]*\\n").replace("list"," {0,3}(?:[*+-]|1[.)]) ").replace("html","</?(?:tag)(?: +|\\n|/?>)|<(?:script|pre|style|textarea|!--)").replace("tag",A).getRegex(),L={...q,table:Z,paragraph:k(z).replace("hr",m).replace("heading"," {0,3}#{1,6}(?:\\s|$)").replace("|lheading","").replace("table",Z).replace("blockquote"," {0,3}>").replace("fences"," {0,3}(?:`{3,}(?=[^`\\n]*\\n)|~{3,})[^\\n]*\\n").replace("list"," {0,3}(?:[*+-]|1[.)]) ").replace("html","</?(?:tag)(?: +|\\n|/?>)|<(?:script|pre|style|textarea|!--)").replace("tag",A).getRegex()},P={...q,html:k("^ *(?:comment *(?:\\n|\\s*$)|<(tag)[\\s\\S]+?</\\1> *(?:\\n{2,}|\\s*$)|<tag(?:\"[^\"]*\"|'[^']*'|\\s[^'\"/>\\s]*)*?/?> *(?:\\n{2,}|\\s*$))").replace("comment",S).replace(/tag/g,"(?!(?:a|em|strong|small|s|cite|q|dfn|abbr|data|time|code|var|samp|kbd|sub|sup|i|b|u|mark|ruby|rt|rp|bdi|bdo|span|br|wbr|ins|del|img)\\b)\\w+(?!:|[^\\w\\s@]*@)\\b").getRegex(),def:/^ *\[([^\]]+)\]: *<?([^\s>]+)>?(?: +(["(][^\n]+[")]))? *(?:\n+|$)/,heading:/^(#{1,6})(.*)(?:\n+|$)/,fences:f,lheading:/^(.+?)\n {0,3}(=+|-+) *(?:\n+|$)/,paragraph:k(z).replace("hr",m).replace("heading"," *#{1,6} *[^\n]").replace("lheading",$).replace("|table","").replace("blockquote"," {0,3}>").replace("|fences","").replace("|list","").replace("|html","").replace("|tag","").getRegex()},Q=/^\\([!"#$%&'()*+,\-./:;<=>?@\[\]\\^_`{|}~])/,v=/^( {2,}|\\)\n(?!\s*$)/,B="\\p{P}\\p{S}",C=k(/^((?![*_])[\spunctuation])/,"u").replace(/punctuation/g,B).getRegex(),M=k(/^(?:\*+(?:((?!\*)[punct])|[^\s*]))|^_+(?:((?!_)[punct])|([^\s_]))/,"u").replace(/punct/g,B).getRegex(),O=k("^[^_*]*?__[^_*]*?\\*[^_*]*?(?=__)|[^*]+(?=[^*])|(?!\\*)[punct](\\*+)(?=[\\s]|$)|[^punct\\s](\\*+)(?!\\*)(?=[punct\\s]|$)|(?!\\*)[punct\\s](\\*+)(?=[^punct\\s])|[\\s](\\*+)(?!\\*)(?=[punct])|(?!\\*)[punct](\\*+)(?!\\*)(?=[punct])|[^punct\\s](\\*+)(?=[^punct\\s])","gu").replace(/punct/g,B).getRegex(),D=k("^[^_*]*?\\*\\*[^_*]*?_[^_*]*?(?=\\*\\*)|[^_]+(?=[^_])|(?!_)[punct](_+)(?=[\\s]|$)|[^punct\\s](_+)(?!_)(?=[punct\\s]|$)|(?!_)[punct\\s](_+)(?=[^punct\\s])|[\\s](_+)(?!_)(?=[punct])|(?!_)[punct](_+)(?!_)(?=[punct])","gu").replace(/punct/g,B).getRegex(),j=k(/\\([punct])/,"gu").replace(/punct/g,B).getRegex(),H=k(/^<(scheme:[^\s\x00-\x1f<>]*|email)>/).replace("scheme",/[a-zA-Z][a-zA-Z0-9+.-]{1,31}/).replace("email",/[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+(@)[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+(?![-_])/).getRegex(),U=k(S).replace("(?:--\x3e|$)","--\x3e").getRegex(),X=k("^comment|^</[a-zA-Z][\\w:-]*\\s*>|^<[a-zA-Z][\\w-]*(?:attribute)*?\\s*/?>|^<\\?[\\s\\S]*?\\?>|^<![a-zA-Z]+\\s[\\s\\S]*?>|^<!\\[CDATA\\[[\\s\\S]*?\\]\\]>").replace("comment",U).replace("attribute",/\s+[a-zA-Z:_][\w.:-]*(?:\s*=\s*"[^"]*"|\s*=\s*'[^']*'|\s*=\s*[^\s"'=<>`]+)?/).getRegex(),F=/(?:\[(?:\\.|[^\[\]\\])*\]|\\.|`[^`]*`|[^\[\]\\`])*?/,N=k(/^!?\[(label)\]\(\s*(href)(?:\s+(title))?\s*\)/).replace("label",F).replace("href",/<(?:\\.|[^\n<>\\])+>|[^\s\x00-\x1f]*/).replace("title",/"(?:\\"?|[^"\\])*"|'(?:\\'?|[^'\\])*'|\((?:\\\)?|[^)\\])*\)/).getRegex(),G=k(/^!?\[(label)\]\[(ref)\]/).replace("label",F).replace("ref",T).getRegex(),J=k(/^!?\[(ref)\](?:\[\])?/).replace("ref",T).getRegex(),K={_backpedal:f,anyPunctuation:j,autolink:H,blockSkip:/\[[^[\]]*?\]\([^\(\)]*?\)|`[^`]*?`|<[^<>]*?>/g,br:v,code:/^(`+)([^`]|[^`][\s\S]*?[^`])\1(?!`)/,del:f,emStrongLDelim:M,emStrongRDelimAst:O,emStrongRDelimUnd:D,escape:Q,link:N,nolink:J,punctuation:C,reflink:G,reflinkSearch:k("reflink|nolink(?!\\()","g").replace("reflink",G).replace("nolink",J).getRegex(),tag:X,text:/^(`+|[^`])(?:(?= {2,}\n)|[\s\S]*?(?:(?=[\\<!\[`*_]|\b_|$)|[^ ](?= {2,}\n)))/,url:f},V={...K,link:k(/^!?\[(label)\]\((.*?)\)/).replace("label",F).getRegex(),reflink:k(/^!?\[(label)\]\s*\[([^\]]*)\]/).replace("label",F).getRegex()},W={...K,escape:k(Q).replace("])","~|])").getRegex(),url:k(/^((?:ftp|https?):\/\/|www\.)(?:[a-zA-Z0-9\-]+\.?)+[^\s<]*|^email/,"i").replace("email",/[A-Za-z0-9._+-]+(@)[a-zA-Z0-9-_]+(?:\.[a-zA-Z0-9-_]*[a-zA-Z0-9])+(?![-_])/).getRegex(),_backpedal:/(?:[^?!.,:;*_'"~()&]+|\([^)]*\)|&(?![a-zA-Z0-9]+;$)|[?!.,:;*_'"~)]+(?!$))+/,del:/^(~~?)(?=[^\s~])([\s\S]*?[^\s~])\1(?=[^~]|$)/,text:/^([`~]+|[^`~])(?:(?= {2,}\n)|(?=[a-zA-Z0-9.!#$%&'*+\/=?_`{\|}~-]+@)|[\s\S]*?(?:(?=[\\<!\[`*~_]|\b_|https?:\/\/|ftp:\/\/|www\.|$)|[^ ](?= {2,}\n)|[^a-zA-Z0-9.!#$%&'*+\/=?_`{\|}~-](?=[a-zA-Z0-9.!#$%&'*+\/=?_`{\|}~-]+@)))/},Y={...W,br:k(v).replace("{2,}","*").getRegex(),text:k(W.text).replace("\\b_","\\b_| {2,}\\n").replace(/\{2,\}/g,"*").getRegex()},ee={normal:q,gfm:L,pedantic:P},te={normal:K,gfm:W,breaks:Y,pedantic:V};class ne{tokens;options;state;tokenizer;inlineQueue;constructor(t){this.tokens=[],this.tokens.links=Object.create(null),this.options=t||e.defaults,this.options.tokenizer=this.options.tokenizer||new w,this.tokenizer=this.options.tokenizer,this.tokenizer.options=this.options,this.tokenizer.lexer=this,this.inlineQueue=[],this.state={inLink:!1,inRawBlock:!1,top:!0};const n={block:ee.normal,inline:te.normal};this.options.pedantic?(n.block=ee.pedantic,n.inline=te.pedantic):this.options.gfm&&(n.block=ee.gfm,this.options.breaks?n.inline=te.breaks:n.inline=te.gfm),this.tokenizer.rules=n}static get rules(){return{block:ee,inline:te}}static lex(e,t){return new ne(t).lex(e)}static lexInline(e,t){return new ne(t).inlineTokens(e)}lex(e){e=e.replace(/\r\n|\r/g,"\n"),this.blockTokens(e,this.tokens);for(let e=0;e<this.inlineQueue.length;e++){const t=this.inlineQueue[e];this.inlineTokens(t.src,t.tokens)}return this.inlineQueue=[],this.tokens}blockTokens(e,t=[]){let n,s,r,i;for(e=this.options.pedantic?e.replace(/\t/g,"    ").replace(/^ +$/gm,""):e.replace(/^( *)(\t+)/gm,((e,t,n)=>t+"    ".repeat(n.length)));e;)if(!(this.options.extensions&&this.options.extensions.block&&this.options.extensions.block.some((s=>!!(n=s.call({lexer:this},e,t))&&(e=e.substring(n.raw.length),t.push(n),!0)))))if(n=this.tokenizer.space(e))e=e.substring(n.raw.length),1===n.raw.length&&t.length>0?t[t.length-1].raw+="\n":t.push(n);else if(n=this.tokenizer.code(e))e=e.substring(n.raw.length),s=t[t.length-1],!s||"paragraph"!==s.type&&"text"!==s.type?t.push(n):(s.raw+="\n"+n.raw,s.text+="\n"+n.text,this.inlineQueue[this.inlineQueue.length-1].src=s.text);else if(n=this.tokenizer.fences(e))e=e.substring(n.raw.length),t.push(n);else if(n=this.tokenizer.heading(e))e=e.substring(n.raw.length),t.push(n);else if(n=this.tokenizer.hr(e))e=e.substring(n.raw.length),t.push(n);else if(n=this.tokenizer.blockquote(e))e=e.substring(n.raw.length),t.push(n);else if(n=this.tokenizer.list(e))e=e.substring(n.raw.length),t.push(n);else if(n=this.tokenizer.html(e))e=e.substring(n.raw.length),t.push(n);else if(n=this.tokenizer.def(e))e=e.substring(n.raw.length),s=t[t.length-1],!s||"paragraph"!==s.type&&"text"!==s.type?this.tokens.links[n.tag]||(this.tokens.links[n.tag]={href:n.href,title:n.title}):(s.raw+="\n"+n.raw,s.text+="\n"+n.raw,this.inlineQueue[this.inlineQueue.length-1].src=s.text);else if(n=this.tokenizer.table(e))e=e.substring(n.raw.length),t.push(n);else if(n=this.tokenizer.lheading(e))e=e.substring(n.raw.length),t.push(n);else{if(r=e,this.options.extensions&&this.options.extensions.startBlock){let t=1/0;const n=e.slice(1);let s;this.options.extensions.startBlock.forEach((e=>{s=e.call({lexer:this},n),"number"==typeof s&&s>=0&&(t=Math.min(t,s))})),t<1/0&&t>=0&&(r=e.substring(0,t+1))}if(this.state.top&&(n=this.tokenizer.paragraph(r)))s=t[t.length-1],i&&"paragraph"===s.type?(s.raw+="\n"+n.raw,s.text+="\n"+n.text,this.inlineQueue.pop(),this.inlineQueue[this.inlineQueue.length-1].src=s.text):t.push(n),i=r.length!==e.length,e=e.substring(n.raw.length);else if(n=this.tokenizer.text(e))e=e.substring(n.raw.length),s=t[t.length-1],s&&"text"===s.type?(s.raw+="\n"+n.raw,s.text+="\n"+n.text,this.inlineQueue.pop(),this.inlineQueue[this.inlineQueue.length-1].src=s.text):t.push(n);else if(e){const t="Infinite loop on byte: "+e.charCodeAt(0);if(this.options.silent){console.error(t);break}throw new Error(t)}}return this.state.top=!0,t}inline(e,t=[]){return this.inlineQueue.push({src:e,tokens:t}),t}inlineTokens(e,t=[]){let n,s,r,i,l,o,a=e;if(this.tokens.links){const e=Object.keys(this.tokens.links);if(e.length>0)for(;null!=(i=this.tokenizer.rules.inline.reflinkSearch.exec(a));)e.includes(i[0].slice(i[0].lastIndexOf("[")+1,-1))&&(a=a.slice(0,i.index)+"["+"a".repeat(i[0].length-2)+"]"+a.slice(this.tokenizer.rules.inline.reflinkSearch.lastIndex))}for(;null!=(i=this.tokenizer.rules.inline.blockSkip.exec(a));)a=a.slice(0,i.index)+"["+"a".repeat(i[0].length-2)+"]"+a.slice(this.tokenizer.rules.inline.blockSkip.lastIndex);for(;null!=(i=this.tokenizer.rules.inline.anyPunctuation.exec(a));)a=a.slice(0,i.index)+"++"+a.slice(this.tokenizer.rules.inline.anyPunctuation.lastIndex);for(;e;)if(l||(o=""),l=!1,!(this.options.extensions&&this.options.extensions.inline&&this.options.extensions.inline.some((s=>!!(n=s.call({lexer:this},e,t))&&(e=e.substring(n.raw.length),t.push(n),!0)))))if(n=this.tokenizer.escape(e))e=e.substring(n.raw.length),t.push(n);else if(n=this.tokenizer.tag(e))e=e.substring(n.raw.length),s=t[t.length-1],s&&"text"===n.type&&"text"===s.type?(s.raw+=n.raw,s.text+=n.text):t.push(n);else if(n=this.tokenizer.link(e))e=e.substring(n.raw.length),t.push(n);else if(n=this.tokenizer.reflink(e,this.tokens.links))e=e.substring(n.raw.length),s=t[t.length-1],s&&"text"===n.type&&"text"===s.type?(s.raw+=n.raw,s.text+=n.text):t.push(n);else if(n=this.tokenizer.emStrong(e,a,o))e=e.substring(n.raw.length),t.push(n);else if(n=this.tokenizer.codespan(e))e=e.substring(n.raw.length),t.push(n);else if(n=this.tokenizer.br(e))e=e.substring(n.raw.length),t.push(n);else if(n=this.tokenizer.del(e))e=e.substring(n.raw.length),t.push(n);else if(n=this.tokenizer.autolink(e))e=e.substring(n.raw.length),t.push(n);else if(this.state.inLink||!(n=this.tokenizer.url(e))){if(r=e,this.options.extensions&&this.options.extensions.startInline){let t=1/0;const n=e.slice(1);let s;this.options.extensions.startInline.forEach((e=>{s=e.call({lexer:this},n),"number"==typeof s&&s>=0&&(t=Math.min(t,s))})),t<1/0&&t>=0&&(r=e.substring(0,t+1))}if(n=this.tokenizer.inlineText(r))e=e.substring(n.raw.length),"_"!==n.raw.slice(-1)&&(o=n.raw.slice(-1)),l=!0,s=t[t.length-1],s&&"text"===s.type?(s.raw+=n.raw,s.text+=n.text):t.push(n);else if(e){const t="Infinite loop on byte: "+e.charCodeAt(0);if(this.options.silent){console.error(t);break}throw new Error(t)}}else e=e.substring(n.raw.length),t.push(n);return t}}class se{options;constructor(t){this.options=t||e.defaults}code(e,t,n){const s=(t||"").match(/^\S*/)?.[0];return e=e.replace(/\n$/,"")+"\n",s?'<pre><code class="language-'+c(s)+'">'+(n?e:c(e,!0))+"</code></pre>\n":"<pre><code>"+(n?e:c(e,!0))+"</code></pre>\n"}blockquote(e){return`<blockquote>\n${e}</blockquote>\n`}html(e,t){return e}heading(e,t,n){return`<h${t}>${e}</h${t}>\n`}hr(){return"<hr>\n"}list(e,t,n){const s=t?"ol":"ul";return"<"+s+(t&&1!==n?' start="'+n+'"':"")+">\n"+e+"</"+s+">\n"}listitem(e,t,n){return`<li>${e}</li>\n`}checkbox(e){return"<input "+(e?'checked="" ':"")+'disabled="" type="checkbox">'}paragraph(e){return`<p>${e}</p>\n`}table(e,t){return t&&(t=`<tbody>${t}</tbody>`),"<table>\n<thead>\n"+e+"</thead>\n"+t+"</table>\n"}tablerow(e){return`<tr>\n${e}</tr>\n`}tablecell(e,t){const n=t.header?"th":"td";return(t.align?`<${n} align="${t.align}">`:`<${n}>`)+e+`</${n}>\n`}strong(e){return`<strong>${e}</strong>`}em(e){return`<em>${e}</em>`}codespan(e){return`<code>${e}</code>`}br(){return"<br>"}del(e){return`<del>${e}</del>`}link(e,t,n){const s=g(e);if(null===s)return n;let r='<a href="'+(e=s)+'"';return t&&(r+=' title="'+t+'"'),r+=">"+n+"</a>",r}image(e,t,n){const s=g(e);if(null===s)return n;let r=`<img src="${e=s}" alt="${n}"`;return t&&(r+=` title="${t}"`),r+=">",r}text(e){return e}}class re{strong(e){return e}em(e){return e}codespan(e){return e}del(e){return e}html(e){return e}text(e){return e}link(e,t,n){return""+n}image(e,t,n){return""+n}br(){return""}}class ie{options;renderer;textRenderer;constructor(t){this.options=t||e.defaults,this.options.renderer=this.options.renderer||new se,this.renderer=this.options.renderer,this.renderer.options=this.options,this.textRenderer=new re}static parse(e,t){return new ie(t).parse(e)}static parseInline(e,t){return new ie(t).parseInline(e)}parse(e,t=!0){let n="";for(let s=0;s<e.length;s++){const r=e[s];if(this.options.extensions&&this.options.extensions.renderers&&this.options.extensions.renderers[r.type]){const e=r,t=this.options.extensions.renderers[e.type].call({parser:this},e);if(!1!==t||!["space","hr","heading","code","table","blockquote","list","html","paragraph","text"].includes(e.type)){n+=t||"";continue}}switch(r.type){case"space":continue;case"hr":n+=this.renderer.hr();continue;case"heading":{const e=r;n+=this.renderer.heading(this.parseInline(e.tokens),e.depth,p(this.parseInline(e.tokens,this.textRenderer)));continue}case"code":{const e=r;n+=this.renderer.code(e.text,e.lang,!!e.escaped);continue}case"table":{const e=r;let t="",s="";for(let t=0;t<e.header.length;t++)s+=this.renderer.tablecell(this.parseInline(e.header[t].tokens),{header:!0,align:e.align[t]});t+=this.renderer.tablerow(s);let i="";for(let t=0;t<e.rows.length;t++){const n=e.rows[t];s="";for(let t=0;t<n.length;t++)s+=this.renderer.tablecell(this.parseInline(n[t].tokens),{header:!1,align:e.align[t]});i+=this.renderer.tablerow(s)}n+=this.renderer.table(t,i);continue}case"blockquote":{const e=r,t=this.parse(e.tokens);n+=this.renderer.blockquote(t);continue}case"list":{const e=r,t=e.ordered,s=e.start,i=e.loose;let l="";for(let t=0;t<e.items.length;t++){const n=e.items[t],s=n.checked,r=n.task;let o="";if(n.task){const e=this.renderer.checkbox(!!s);i?n.tokens.length>0&&"paragraph"===n.tokens[0].type?(n.tokens[0].text=e+" "+n.tokens[0].text,n.tokens[0].tokens&&n.tokens[0].tokens.length>0&&"text"===n.tokens[0].tokens[0].type&&(n.tokens[0].tokens[0].text=e+" "+n.tokens[0].tokens[0].text)):n.tokens.unshift({type:"text",text:e+" "}):o+=e+" "}o+=this.parse(n.tokens,i),l+=this.renderer.listitem(o,r,!!s)}n+=this.renderer.list(l,t,s);continue}case"html":{const e=r;n+=this.renderer.html(e.text,e.block);continue}case"paragraph":{const e=r;n+=this.renderer.paragraph(this.parseInline(e.tokens));continue}case"text":{let i=r,l=i.tokens?this.parseInline(i.tokens):i.text;for(;s+1<e.length&&"text"===e[s+1].type;)i=e[++s],l+="\n"+(i.tokens?this.parseInline(i.tokens):i.text);n+=t?this.renderer.paragraph(l):l;continue}default:{const e='Token with "'+r.type+'" type was not found.';if(this.options.silent)return console.error(e),"";throw new Error(e)}}}return n}parseInline(e,t){t=t||this.renderer;let n="";for(let s=0;s<e.length;s++){const r=e[s];if(this.options.extensions&&this.options.extensions.renderers&&this.options.extensions.renderers[r.type]){const e=this.options.extensions.renderers[r.type].call({parser:this},r);if(!1!==e||!["escape","html","link","image","strong","em","codespan","br","del","text"].includes(r.type)){n+=e||"";continue}}switch(r.type){case"escape":{const e=r;n+=t.text(e.text);break}case"html":{const e=r;n+=t.html(e.text);break}case"link":{const e=r;n+=t.link(e.href,e.title,this.parseInline(e.tokens,t));break}case"image":{const e=r;n+=t.image(e.href,e.title,e.text);break}case"strong":{const e=r;n+=t.strong(this.parseInline(e.tokens,t));break}case"em":{const e=r;n+=t.em(this.parseInline(e.tokens,t));break}case"codespan":{const e=r;n+=t.codespan(e.text);break}case"br":n+=t.br();break;case"del":{const e=r;n+=t.del(this.parseInline(e.tokens,t));break}case"text":{const e=r;n+=t.text(e.text);break}default:{const e='Token with "'+r.type+'" type was not found.';if(this.options.silent)return console.error(e),"";throw new Error(e)}}}return n}}class le{options;constructor(t){this.options=t||e.defaults}static passThroughHooks=new Set(["preprocess","postprocess","processAllTokens"]);preprocess(e){return e}postprocess(e){return e}processAllTokens(e){return e}}class oe{defaults={async:!1,breaks:!1,extensions:null,gfm:!0,hooks:null,pedantic:!1,renderer:null,silent:!1,tokenizer:null,walkTokens:null};options=this.setOptions;parse=this.#e(ne.lex,ie.parse);parseInline=this.#e(ne.lexInline,ie.parseInline);Parser=ie;Renderer=se;TextRenderer=re;Lexer=ne;Tokenizer=w;Hooks=le;constructor(...e){this.use(...e)}walkTokens(e,t){let n=[];for(const s of e)switch(n=n.concat(t.call(this,s)),s.type){case"table":{const e=s;for(const s of e.header)n=n.concat(this.walkTokens(s.tokens,t));for(const s of e.rows)for(const e of s)n=n.concat(this.walkTokens(e.tokens,t));break}case"list":{const e=s;n=n.concat(this.walkTokens(e.items,t));break}default:{const e=s;this.defaults.extensions?.childTokens?.[e.type]?this.defaults.extensions.childTokens[e.type].forEach((s=>{const r=e[s].flat(1/0);n=n.concat(this.walkTokens(r,t))})):e.tokens&&(n=n.concat(this.walkTokens(e.tokens,t)))}}return n}use(...e){const t=this.defaults.extensions||{renderers:{},childTokens:{}};return e.forEach((e=>{const n={...e};if(n.async=this.defaults.async||n.async||!1,e.extensions&&(e.extensions.forEach((e=>{if(!e.name)throw new Error("extension name required");if("renderer"in e){const n=t.renderers[e.name];t.renderers[e.name]=n?function(...t){let s=e.renderer.apply(this,t);return!1===s&&(s=n.apply(this,t)),s}:e.renderer}if("tokenizer"in e){if(!e.level||"block"!==e.level&&"inline"!==e.level)throw new Error("extension level must be 'block' or 'inline'");const n=t[e.level];n?n.unshift(e.tokenizer):t[e.level]=[e.tokenizer],e.start&&("block"===e.level?t.startBlock?t.startBlock.push(e.start):t.startBlock=[e.start]:"inline"===e.level&&(t.startInline?t.startInline.push(e.start):t.startInline=[e.start]))}"childTokens"in e&&e.childTokens&&(t.childTokens[e.name]=e.childTokens)})),n.extensions=t),e.renderer){const t=this.defaults.renderer||new se(this.defaults);for(const n in e.renderer){if(!(n in t))throw new Error(`renderer '${n}' does not exist`);if("options"===n)continue;const s=n,r=e.renderer[s],i=t[s];t[s]=(...e)=>{let n=r.apply(t,e);return!1===n&&(n=i.apply(t,e)),n||""}}n.renderer=t}if(e.tokenizer){const t=this.defaults.tokenizer||new w(this.defaults);for(const n in e.tokenizer){if(!(n in t))throw new Error(`tokenizer '${n}' does not exist`);if(["options","rules","lexer"].includes(n))continue;const s=n,r=e.tokenizer[s],i=t[s];t[s]=(...e)=>{let n=r.apply(t,e);return!1===n&&(n=i.apply(t,e)),n}}n.tokenizer=t}if(e.hooks){const t=this.defaults.hooks||new le;for(const n in e.hooks){if(!(n in t))throw new Error(`hook '${n}' does not exist`);if("options"===n)continue;const s=n,r=e.hooks[s],i=t[s];le.passThroughHooks.has(n)?t[s]=e=>{if(this.defaults.async)return Promise.resolve(r.call(t,e)).then((e=>i.call(t,e)));const n=r.call(t,e);return i.call(t,n)}:t[s]=(...e)=>{let n=r.apply(t,e);return!1===n&&(n=i.apply(t,e)),n}}n.hooks=t}if(e.walkTokens){const t=this.defaults.walkTokens,s=e.walkTokens;n.walkTokens=function(e){let n=[];return n.push(s.call(this,e)),t&&(n=n.concat(t.call(this,e))),n}}this.defaults={...this.defaults,...n}})),this}setOptions(e){return this.defaults={...this.defaults,...e},this}lexer(e,t){return ne.lex(e,t??this.defaults)}parser(e,t){return ie.parse(e,t??this.defaults)}#e(e,t){return(n,s)=>{const r={...s},i={...this.defaults,...r};!0===this.defaults.async&&!1===r.async&&(i.silent||console.warn("marked(): The async option was set to true by an extension. The async: false option sent to parse will be ignored."),i.async=!0);const l=this.#t(!!i.silent,!!i.async);if(null==n)return l(new Error("marked(): input parameter is undefined or null"));if("string"!=typeof n)return l(new Error("marked(): input parameter is of type "+Object.prototype.toString.call(n)+", string expected"));if(i.hooks&&(i.hooks.options=i),i.async)return Promise.resolve(i.hooks?i.hooks.preprocess(n):n).then((t=>e(t,i))).then((e=>i.hooks?i.hooks.processAllTokens(e):e)).then((e=>i.walkTokens?Promise.all(this.walkTokens(e,i.walkTokens)).then((()=>e)):e)).then((e=>t(e,i))).then((e=>i.hooks?i.hooks.postprocess(e):e)).catch(l);try{i.hooks&&(n=i.hooks.preprocess(n));let s=e(n,i);i.hooks&&(s=i.hooks.processAllTokens(s)),i.walkTokens&&this.walkTokens(s,i.walkTokens);let r=t(s,i);return i.hooks&&(r=i.hooks.postprocess(r)),r}catch(e){return l(e)}}}#t(e,t){return n=>{if(n.message+="\nPlease report this to https://github.com/markedjs/marked.",e){const e="<p>An error occurred:</p><pre>"+c(n.message+"",!0)+"</pre>";return t?Promise.resolve(e):e}if(t)return Promise.reject(n);throw n}}}const ae=new oe;function ce(e,t){return ae.parse(e,t)}ce.options=ce.setOptions=function(e){return ae.setOptions(e),ce.defaults=ae.defaults,n(ce.defaults),ce},ce.getDefaults=t,ce.defaults=e.defaults,ce.use=function(...e){return ae.use(...e),ce.defaults=ae.defaults,n(ce.defaults),ce},ce.walkTokens=function(e,t){return ae.walkTokens(e,t)},ce.parseInline=ae.parseInline,ce.Parser=ie,ce.parser=ie.parse,ce.Renderer=se,ce.TextRenderer=re,ce.Lexer=ne,ce.lexer=ne.lex,ce.Tokenizer=w,ce.Hooks=le,ce.parse=ce;const he=ce.options,pe=ce.setOptions,ue=ce.use,ke=ce.walkTokens,ge=ce.parseInline,fe=ce,de=ie.parse,xe=ne.lex;e.Hooks=le,e.Lexer=ne,e.Marked=oe,e.Parser=ie,e.Renderer=se,e.TextRenderer=re,e.Tokenizer=w,e.getDefaults=t,e.lexer=xe,e.marked=ce,e.options=he,e.parse=fe,e.parseInline=ge,e.parser=de,e.setOptions=pe,e.use=ue,e.walkTokens=ke}));</script>
<script>/*! @license DOMPurify 3.1.6 | (c) Cure53 and other contributors | Released under the Apache license 2.0 and Mozilla Public License 2.0 | github.com/cure53/DOMPurify/blob/3.1.6/LICENSE */
!function(e,t){"object"==typeof exports&&"undefined"!=typeof module?module.exports=t():"function"==typeof define&&define.amd?define(t):(e="undefined"!=typeof globalThis?globalThis:e||self).DOMPurify=t()}(this,(function(){"use strict";const{entries:e,setPrototypeOf:t,isFrozen:n,getPrototypeOf:o,getOwnPropertyDescriptor:r}=Object;let{freeze:i,seal:a,create:l}=Object,{apply:c,construct:s}="undefined"!=typeof Reflect&&Reflect;i||(i=function(e){return e}),a||(a=function(e){return e}),c||(c=function(e,t,n){return e.apply(t,n)}),s||(s=function(e,t){return new e(...t)});const u=b(Array.prototype.forEach),m=b(Array.prototype.pop),p=b(Array.prototype.push),f=b(String.prototype.toLowerCase),d=b(String.prototype.toString),h=b(String.prototype.match),g=b(String.prototype.replace),T=b(String.prototype.indexOf),y=b(String.prototype.trim),E=b(Object.prototype.hasOwnProperty),_=b(RegExp.prototype.test),A=(N=TypeError,function(){for(var e=arguments.length,t=new Array(e),n=0;n<e;n++)t[n]=arguments[n];return s(N,t)});var N;function b(e){return function(t){for(var n=arguments.length,o=new Array(n>1?n-1:0),r=1;r<n;r++)o[r-1]=arguments[r];return c(e,t,o)}}function S(e,o){let r=arguments.length>2&&void 0!==arguments[2]?arguments[2]:f;t&&t(e,null);let i=o.length;for(;i--;){let t=o[i];if("string"==typeof t){const e=r(t);e!==t&&(n(o)||(o[i]=e),t=e)}e[t]=!0}return e}function R(e){for(let t=0;t<e.length;t++){E(e,t)||(e[t]=null)}return e}function w(t){const n=l(null);for(const[o,r]of e(t)){E(t,o)&&(Array.isArray(r)?n[o]=R(r):r&&"object"==typeof r&&r.constructor===Object?n[o]=w(r):n[o]=r)}return n}function C(e,t){for(;null!==e;){const n=r(e,t);if(n){if(n.get)return b(n.get);if("function"==typeof n.value)return b(n.value)}e=o(e)}return function(){return null}}const L=i(["a","abbr","acronym","address","area","article","aside","audio","b","bdi","bdo","big","blink","blockquote","body","br","button","canvas","caption","center","cite","code","col","colgroup","content","data","datalist","dd","decorator","del","details","dfn","dialog","dir","div","dl","dt","element","em","fieldset","figcaption","figure","font","footer","form","h1","h2","h3","h4","h5","h6","head","header","hgroup","hr","html","i","img","input","ins","kbd","label","legend","li","main","map","mark","marquee","menu","menuitem","meter","nav","nobr","ol","optgroup","option","output","p","picture","pre","progress","q","rp","rt","ruby","s","samp","section","select","shadow","small","source","spacer","span","strike","strong","style","sub","summary","sup","table","tbody","td","template","textarea","tfoot","th","thead","time","tr","track","tt","u","ul","var","video","wbr"]),D=i(["svg","a","altglyph","altglyphdef","altglyphitem","animatecolor","animatemotion","animatetransform","circle","clippath","defs","desc","ellipse","filter","font","g","glyph","glyphref","hkern","image","line","lineargradient","marker","mask","metadata","mpath","path","pattern","polygon","polyline","radialgradient","rect","stop","style","switch","symbol","text","textpath","title","tref","tspan","view","vkern"]),v=i(["feBlend","feColorMatrix","feComponentTransfer","feComposite","feConvolveMatrix","feDiffuseLighting","feDisplacementMap","feDistantLight","feDropShadow","feFlood","feFuncA","feFuncB","feFuncG","feFuncR","feGaussianBlur","feImage","feMerge","feMergeNode","feMorphology","feOffset","fePointLight","feSpecularLighting","feSpotLight","feTile","feTurbulence"]),O=i(["animate","color-profile","cursor","discard","font-face","font-face-format","font-face-name","font-face-src","font-face-uri","foreignobject","hatch","hatchpath","mesh","meshgradient","meshpatch","meshrow","missing-glyph","script","set","solidcolor","unknown","use"]),x=i(["math","menclose","merror","mfenced","mfrac","mglyph","mi","mlabeledtr","mmultiscripts","mn","mo","mover","mpadded","mphantom","mroot","mrow","ms","mspace","msqrt","mstyle","msub","msup","msubsup","mtable","mtd","mtext","mtr","munder","munderover","mprescripts"]),k=i(["maction","maligngroup","malignmark","mlongdiv","mscarries","mscarry","msgroup","mstack","msline","msrow","semantics","annotation","annotation-xml","mprescripts","none"]),M=i(["#text"]),I=i(["accept","action","align","alt","autocapitalize","autocomplete","autopictureinpicture","autoplay","background","bgcolor","border","capture","cellpadding","cellspacing","checked","cite","class","clear","color","cols","colspan","controls","controlslist","coords","crossorigin","datetime","decoding","default","dir","disabled","disablepictureinpicture","disableremoteplayback","download","draggable","enctype","enterkeyhint","face","for","headers","height","hidden","high","href","hreflang","id","inputmode","integrity","ismap","kind","label","lang","list","loading","loop","low","max","maxlength","media","method","min","minlength","multiple","muted","name","nonce","noshade","novalidate","nowrap","open","optimum","pattern","placeholder","playsinline","popover","popovertarget","popovertargetaction","poster","preload","pubdate","radiogroup","readonly","rel","required","rev","reversed","role","rows","rowspan","spellcheck","scope","selected","shape","size","sizes","span","srclang","start","src","srcset","step","style","summary","tabindex","title","translate","type","usemap","valign","value","width","wrap","xmlns","slot"]),U=i(["accent-height","accumulate","additive","alignment-baseline","ascent","attributename","attributetype","azimuth","basefrequency","baseline-shift","begin","bias","by","class","clip","clippathunits","clip-path","clip-rule","color","color-interpolation","color-interpolation-filters","color-profile","color-rendering","cx","cy","d","dx","dy","diffuseconstant","direction","display","divisor","dur","edgemode","elevation","end","fill","fill-opacity","fill-rule","filter","filterunits","flood-color","flood-opacity","font-family","font-size","font-size-adjust","font-stretch","font-style","font-variant","font-weight","fx","fy","g1","g2","glyph-name","glyphref","gradientunits","gradienttransform","height","href","id","image-rendering","in","in2","k","k1","k2","k3","k4","kerning","keypoints","keysplines","keytimes","lang","lengthadjust","letter-spacing","kernelmatrix","kernelunitlength","lighting-color","local","marker-end","marker-mid","marker-start","markerheight","markerunits","markerwidth","maskcontentunits","maskunits","max","mask","media","method","mode","min","name","numoctaves","offset","operator","opacity","order","orient","orientation","origin","overflow","paint-order","path","pathlength","patterncontentunits","patterntransform","patternunits","points","preservealpha","preserveaspectratio","primitiveunits","r","rx","ry","radius","refx","refy","repeatcount","repeatdur","restart","result","rotate","scale","seed","shape-rendering","specularconstant","specularexponent","spreadmethod","startoffset","stddeviation","stitchtiles","stop-color","stop-opacity","stroke-dasharray","stroke-dashoffset","stroke-linecap","stroke-linejoin","stroke-miterlimit","stroke-opacity","stroke","stroke-width","style","surfacescale","systemlanguage","tabindex","targetx","targety","transform","transform-origin","text-anchor","text-decoration","text-rendering","textlength","type","u1","u2","unicode","values","viewbox","visibility","version","vert-adv-y","vert-origin-x","vert-origin-y","width","word-spacing","wrap","writing-mode","xchannelselector","ychannelselector","x","x1","x2","xmlns","y","y1","y2","z","zoomandpan"]),P=i(["accent","accentunder","align","bevelled","close","columnsalign","columnlines","columnspan","denomalign","depth","dir","display","displaystyle","encoding","fence","frame","height","href","id","largeop","length","linethickness","lspace","lquote","mathbackground","mathcolor","mathsize","mathvariant","maxsize","minsize","movablelimits","notation","numalign","open","rowalign","rowlines","rowspacing","rowspan","rspace","rquote","scriptlevel","scriptminsize","scriptsizemultiplier","selection","separator","separators","stretchy","subscriptshift","supscriptshift","symmetric","voffset","width","xmlns"]),F=i(["xlink:href","xml:id","xlink:title","xml:space","xmlns:xlink"]),H=a(/\{\{[\w\W]*|[\w\W]*\}\}/gm),z=a(/<%[\w\W]*|[\w\W]*%>/gm),B=a(/\${[\w\W]*}/gm),W=a(/^data-[\-\w.\u00B7-\uFFFF]/),G=a(/^aria-[\-\w]+$/),Y=a(/^(?:(?:(?:f|ht)tps?|mailto|tel|callto|sms|cid|xmpp):|[^a-z]|[a-z+.\-]+(?:[^a-z+.\-:]|$))/i),j=a(/^(?:\w+script|data):/i),X=a(/[\u0000-\u0020\u00A0\u1680\u180E\u2000-\u2029\u205F\u3000]/g),q=a(/^html$/i),$=a(/^[a-z][.\w]*(-[.\w]+)+$/i);var K=Object.freeze({__proto__:null,MUSTACHE_EXPR:H,ERB_EXPR:z,TMPLIT_EXPR:B,DATA_ATTR:W,ARIA_ATTR:G,IS_ALLOWED_URI:Y,IS_SCRIPT_OR_DATA:j,ATTR_WHITESPACE:X,DOCTYPE_NAME:q,CUSTOM_ELEMENT:$});const V=1,Z=3,J=7,Q=8,ee=9,te=function(){return"undefined"==typeof window?null:window};var ne=function t(){let n=arguments.length>0&&void 0!==arguments[0]?arguments[0]:te();const o=e=>t(e);if(o.version="3.1.6",o.removed=[],!n||!n.document||n.document.nodeType!==ee)return o.isSupported=!1,o;let{document:r}=n;const a=r,c=a.currentScript,{DocumentFragment:s,HTMLTemplateElement:N,Node:b,Element:R,NodeFilter:H,NamedNodeMap:z=n.NamedNodeMap||n.MozNamedAttrMap,HTMLFormElement:B,DOMParser:W,trustedTypes:G}=n,j=R.prototype,X=C(j,"cloneNode"),$=C(j,"remove"),ne=C(j,"nextSibling"),oe=C(j,"childNodes"),re=C(j,"parentNode");if("function"==typeof N){const e=r.createElement("template");e.content&&e.content.ownerDocument&&(r=e.content.ownerDocument)}let ie,ae="";const{implementation:le,createNodeIterator:ce,createDocumentFragment:se,getElementsByTagName:ue}=r,{importNode:me}=a;let pe={};o.isSupported="function"==typeof e&&"function"==typeof re&&le&&void 0!==le.createHTMLDocument;const{MUSTACHE_EXPR:fe,ERB_EXPR:de,TMPLIT_EXPR:he,DATA_ATTR:ge,ARIA_ATTR:Te,IS_SCRIPT_OR_DATA:ye,ATTR_WHITESPACE:Ee,CUSTOM_ELEMENT:_e}=K;let{IS_ALLOWED_URI:Ae}=K,Ne=null;const be=S({},[...L,...D,...v,...x,...M]);let Se=null;const Re=S({},[...I,...U,...P,...F]);let we=Object.seal(l(null,{tagNameCheck:{writable:!0,configurable:!1,enumerable:!0,value:null},attributeNameCheck:{writable:!0,configurable:!1,enumerable:!0,value:null},allowCustomizedBuiltInElements:{writable:!0,configurable:!1,enumerable:!0,value:!1}})),Ce=null,Le=null,De=!0,ve=!0,Oe=!1,xe=!0,ke=!1,Me=!0,Ie=!1,Ue=!1,Pe=!1,Fe=!1,He=!1,ze=!1,Be=!0,We=!1,Ge=!0,Ye=!1,je={},Xe=null;const qe=S({},["annotation-xml","audio","colgroup","desc","foreignobject","head","iframe","math","mi","mn","mo","ms","mtext","noembed","noframes","noscript","plaintext","script","style","svg","template","thead","title","video","xmp"]);let $e=null;const Ke=S({},["audio","video","img","source","image","track"]);let Ve=null;const Ze=S({},["alt","class","for","id","label","name","pattern","placeholder","role","summary","title","value","style","xmlns"]),Je="http://www.w3.org/1998/Math/MathML",Qe="http://www.w3.org/2000/svg",et="http://www.w3.org/1999/xhtml";let tt=et,nt=!1,ot=null;const rt=S({},[Je,Qe,et],d);let it=null;const at=["application/xhtml+xml","text/html"];let lt=null,ct=null;const st=r.createElement("form"),ut=function(e){return e instanceof RegExp||e instanceof Function},mt=function(){let e=arguments.length>0&&void 0!==arguments[0]?arguments[0]:{};if(!ct||ct!==e){if(e&&"object"==typeof e||(e={}),e=w(e),it=-1===at.indexOf(e.PARSER_MEDIA_TYPE)?"text/html":e.PARSER_MEDIA_TYPE,lt="application/xhtml+xml"===it?d:f,Ne=E(e,"ALLOWED_TAGS")?S({},e.ALLOWED_TAGS,lt):be,Se=E(e,"ALLOWED_ATTR")?S({},e.ALLOWED_ATTR,lt):Re,ot=E(e,"ALLOWED_NAMESPACES")?S({},e.ALLOWED_NAMESPACES,d):rt,Ve=E(e,"ADD_URI_SAFE_ATTR")?S(w(Ze),e.ADD_URI_SAFE_ATTR,lt):Ze,$e=E(e,"ADD_DATA_URI_TAGS")?S(w(Ke),e.ADD_DATA_URI_TAGS,lt):Ke,Xe=E(e,"FORBID_CONTENTS")?S({},e.FORBID_CONTENTS,lt):qe,Ce=E(e,"FORBID_TAGS")?S({},e.FORBID_TAGS,lt):{},Le=E(e,"FORBID_ATTR")?S({},e.FORBID_ATTR,lt):{},je=!!E(e,"USE_PROFILES")&&e.USE_PROFILES,De=!1!==e.ALLOW_ARIA_ATTR,ve=!1!==e.ALLOW_DATA_ATTR,Oe=e.ALLOW_UNKNOWN_PROTOCOLS||!1,xe=!1!==e.ALLOW_SELF_CLOSE_IN_ATTR,ke=e.SAFE_FOR_TEMPLATES||!1,Me=!1!==e.SAFE_FOR_XML,Ie=e.WHOLE_DOCUMENT||!1,Fe=e.RETURN_DOM||!1,He=e.RETURN_DOM_FRAGMENT||!1,ze=e.RETURN_TRUSTED_TYPE||!1,Pe=e.FORCE_BODY||!1,Be=!1!==e.SANITIZE_DOM,We=e.SANITIZE_NAMED_PROPS||!1,Ge=!1!==e.KEEP_CONTENT,Ye=e.IN_PLACE||!1,Ae=e.ALLOWED_URI_REGEXP||Y,tt=e.NAMESPACE||et,we=e.CUSTOM_ELEMENT_HANDLING||{},e.CUSTOM_ELEMENT_HANDLING&&ut(e.CUSTOM_ELEMENT_HANDLING.tagNameCheck)&&(we.tagNameCheck=e.CUSTOM_ELEMENT_HANDLING.tagNameCheck),e.CUSTOM_ELEMENT_HANDLING&&ut(e.CUSTOM_ELEMENT_HANDLING.attributeNameCheck)&&(we.attributeNameCheck=e.CUSTOM_ELEMENT_HANDLING.attributeNameCheck),e.CUSTOM_ELEMENT_HANDLING&&"boolean"==typeof e.CUSTOM_ELEMENT_HANDLING.allowCustomizedBuiltInElements&&(we.allowCustomizedBuiltInElements=e.CUSTOM_ELEMENT_HANDLING.allowCustomizedBuiltInElements),ke&&(ve=!1),He&&(Fe=!0),je&&(Ne=S({},M),Se=[],!0===je.html&&(S(Ne,L),S(Se,I)),!0===je.svg&&(S(Ne,D),S(Se,U),S(Se,F)),!0===je.svgFilters&&(S(Ne,v),S(Se,U),S(Se,F)),!0===je.mathMl&&(S(Ne,x),S(Se,P),S(Se,F))),e.ADD_TAGS&&(Ne===be&&(Ne=w(Ne)),S(Ne,e.ADD_TAGS,lt)),e.ADD_ATTR&&(Se===Re&&(Se=w(Se)),S(Se,e.ADD_ATTR,lt)),e.ADD_URI_SAFE_ATTR&&S(Ve,e.ADD_URI_SAFE_ATTR,lt),e.FORBID_CONTENTS&&(Xe===qe&&(Xe=w(Xe)),S(Xe,e.FORBID_CONTENTS,lt)),Ge&&(Ne["#text"]=!0),Ie&&S(Ne,["html","head","body"]),Ne.table&&(S(Ne,["tbody"]),delete Ce.tbody),e.TRUSTED_TYPES_POLICY){if("function"!=typeof e.TRUSTED_TYPES_POLICY.createHTML)throw A('TRUSTED_TYPES_POLICY configuration option must provide a "createHTML" hook.');if("function"!=typeof e.TRUSTED_TYPES_POLICY.createScriptURL)throw A('TRUSTED_TYPES_POLICY configuration option must provide a "createScriptURL" hook.');ie=e.TRUSTED_TYPES_POLICY,ae=ie.createHTML("")}else void 0===ie&&(ie=function(e,t){if("object"!=typeof e||"function"!=typeof e.createPolicy)return null;let n=null;const o="data-tt-policy-suffix";t&&t.hasAttribute(o)&&(n=t.getAttribute(o));const r="dompurify"+(n?"#"+n:"");try{return e.createPolicy(r,{createHTML:e=>e,createScriptURL:e=>e})}catch(e){return console.warn("TrustedTypes policy "+r+" could not be created."),null}}(G,c)),null!==ie&&"string"==typeof ae&&(ae=ie.createHTML(""));i&&i(e),ct=e}},pt=S({},["mi","mo","mn","ms","mtext"]),ft=S({},["foreignobject","annotation-xml"]),dt=S({},["title","style","font","a","script"]),ht=S({},[...D,...v,...O]),gt=S({},[...x,...k]),Tt=function(e){p(o.removed,{element:e});try{re(e).removeChild(e)}catch(t){$(e)}},yt=function(e,t){try{p(o.removed,{attribute:t.getAttributeNode(e),from:t})}catch(e){p(o.removed,{attribute:null,from:t})}if(t.removeAttribute(e),"is"===e&&!Se[e])if(Fe||He)try{Tt(t)}catch(e){}else try{t.setAttribute(e,"")}catch(e){}},Et=function(e){let t=null,n=null;if(Pe)e="<remove></remove>"+e;else{const t=h(e,/^[\r\n\t ]+/);n=t&&t[0]}"application/xhtml+xml"===it&&tt===et&&(e='<html xmlns="http://www.w3.org/1999/xhtml"><head></head><body>'+e+"</body></html>");const o=ie?ie.createHTML(e):e;if(tt===et)try{t=(new W).parseFromString(o,it)}catch(e){}if(!t||!t.documentElement){t=le.createDocument(tt,"template",null);try{t.documentElement.innerHTML=nt?ae:o}catch(e){}}const i=t.body||t.documentElement;return e&&n&&i.insertBefore(r.createTextNode(n),i.childNodes[0]||null),tt===et?ue.call(t,Ie?"html":"body")[0]:Ie?t.documentElement:i},_t=function(e){return ce.call(e.ownerDocument||e,e,H.SHOW_ELEMENT|H.SHOW_COMMENT|H.SHOW_TEXT|H.SHOW_PROCESSING_INSTRUCTION|H.SHOW_CDATA_SECTION,null)},At=function(e){return e instanceof B&&("string"!=typeof e.nodeName||"string"!=typeof e.textContent||"function"!=typeof e.removeChild||!(e.attributes instanceof z)||"function"!=typeof e.removeAttribute||"function"!=typeof e.setAttribute||"string"!=typeof e.namespaceURI||"function"!=typeof e.insertBefore||"function"!=typeof e.hasChildNodes)},Nt=function(e){return"function"==typeof b&&e instanceof b},bt=function(e,t,n){pe[e]&&u(pe[e],(e=>{e.call(o,t,n,ct)}))},St=function(e){let t=null;if(bt("beforeSanitizeElements",e,null),At(e))return Tt(e),!0;const n=lt(e.nodeName);if(bt("uponSanitizeElement",e,{tagName:n,allowedTags:Ne}),e.hasChildNodes()&&!Nt(e.firstElementChild)&&_(/<[/\w]/g,e.innerHTML)&&_(/<[/\w]/g,e.textContent))return Tt(e),!0;if(e.nodeType===J)return Tt(e),!0;if(Me&&e.nodeType===Q&&_(/<[/\w]/g,e.data))return Tt(e),!0;if(!Ne[n]||Ce[n]){if(!Ce[n]&&wt(n)){if(we.tagNameCheck instanceof RegExp&&_(we.tagNameCheck,n))return!1;if(we.tagNameCheck instanceof Function&&we.tagNameCheck(n))return!1}if(Ge&&!Xe[n]){const t=re(e)||e.parentNode,n=oe(e)||e.childNodes;if(n&&t){for(let o=n.length-1;o>=0;--o){const r=X(n[o],!0);r.__removalCount=(e.__removalCount||0)+1,t.insertBefore(r,ne(e))}}}return Tt(e),!0}return e instanceof R&&!function(e){let t=re(e);t&&t.tagName||(t={namespaceURI:tt,tagName:"template"});const n=f(e.tagName),o=f(t.tagName);return!!ot[e.namespaceURI]&&(e.namespaceURI===Qe?t.namespaceURI===et?"svg"===n:t.namespaceURI===Je?"svg"===n&&("annotation-xml"===o||pt[o]):Boolean(ht[n]):e.namespaceURI===Je?t.namespaceURI===et?"math"===n:t.namespaceURI===Qe?"math"===n&&ft[o]:Boolean(gt[n]):e.namespaceURI===et?!(t.namespaceURI===Qe&&!ft[o])&&!(t.namespaceURI===Je&&!pt[o])&&!gt[n]&&(dt[n]||!ht[n]):!("application/xhtml+xml"!==it||!ot[e.namespaceURI]))}(e)?(Tt(e),!0):"noscript"!==n&&"noembed"!==n&&"noframes"!==n||!_(/<\/no(script|embed|frames)/i,e.innerHTML)?(ke&&e.nodeType===Z&&(t=e.textContent,u([fe,de,he],(e=>{t=g(t,e," ")})),e.textContent!==t&&(p(o.removed,{element:e.cloneNode()}),e.textContent=t)),bt("afterSanitizeElements",e,null),!1):(Tt(e),!0)},Rt=function(e,t,n){if(Be&&("id"===t||"name"===t)&&(n in r||n in st))return!1;if(ve&&!Le[t]&&_(ge,t));else if(De&&_(Te,t));else if(!Se[t]||Le[t]){if(!(wt(e)&&(we.tagNameCheck instanceof RegExp&&_(we.tagNameCheck,e)||we.tagNameCheck instanceof Function&&we.tagNameCheck(e))&&(we.attributeNameCheck instanceof RegExp&&_(we.attributeNameCheck,t)||we.attributeNameCheck instanceof Function&&we.attributeNameCheck(t))||"is"===t&&we.allowCustomizedBuiltInElements&&(we.tagNameCheck instanceof RegExp&&_(we.tagNameCheck,n)||we.tagNameCheck instanceof Function&&we.tagNameCheck(n))))return!1}else if(Ve[t]);else if(_(Ae,g(n,Ee,"")));else if("src"!==t&&"xlink:href"!==t&&"href"!==t||"script"===e||0!==T(n,"data:")||!$e[e]){if(Oe&&!_(ye,g(n,Ee,"")));else if(n)return!1}else;return!0},wt=function(e){return"annotation-xml"!==e&&h(e,_e)},Ct=function(e){bt("beforeSanitizeAttributes",e,null);const{attributes:t}=e;if(!t)return;const n={attrName:"",attrValue:"",keepAttr:!0,allowedAttributes:Se};let r=t.length;for(;r--;){const i=t[r],{name:a,namespaceURI:l,value:c}=i,s=lt(a);let p="value"===a?c:y(c);if(n.attrName=s,n.attrValue=p,n.keepAttr=!0,n.forceKeepAttr=void 0,bt("uponSanitizeAttribute",e,n),p=n.attrValue,Me&&_(/((--!?|])>)|<\/(style|title)/i,p)){yt(a,e);continue}if(n.forceKeepAttr)continue;if(yt(a,e),!n.keepAttr)continue;if(!xe&&_(/\/>/i,p)){yt(a,e);continue}ke&&u([fe,de,he],(e=>{p=g(p,e," ")}));const f=lt(e.nodeName);if(Rt(f,s,p)){if(!We||"id"!==s&&"name"!==s||(yt(a,e),p="user-content-"+p),ie&&"object"==typeof G&&"function"==typeof G.getAttributeType)if(l);else switch(G.getAttributeType(f,s)){case"TrustedHTML":p=ie.createHTML(p);break;case"TrustedScriptURL":p=ie.createScriptURL(p)}try{l?e.setAttributeNS(l,a,p):e.setAttribute(a,p),At(e)?Tt(e):m(o.removed)}catch(e){}}}bt("afterSanitizeAttributes",e,null)},Lt=function e(t){let n=null;const o=_t(t);for(bt("beforeSanitizeShadowDOM",t,null);n=o.nextNode();)bt("uponSanitizeShadowNode",n,null),St(n)||(n.content instanceof s&&e(n.content),Ct(n));bt("afterSanitizeShadowDOM",t,null)};return o.sanitize=function(e){let t=arguments.length>1&&void 0!==arguments[1]?arguments[1]:{},n=null,r=null,i=null,l=null;if(nt=!e,nt&&(e="\x3c!--\x3e"),"string"!=typeof e&&!Nt(e)){if("function"!=typeof e.toString)throw A("toString is not a function");if("string"!=typeof(e=e.toString()))throw A("dirty is not a string, aborting")}if(!o.isSupported)return e;if(Ue||mt(t),o.removed=[],"string"==typeof e&&(Ye=!1),Ye){if(e.nodeName){const t=lt(e.nodeName);if(!Ne[t]||Ce[t])throw A("root node is forbidden and cannot be sanitized in-place")}}else if(e instanceof b)n=Et("\x3c!----\x3e"),r=n.ownerDocument.importNode(e,!0),r.nodeType===V&&"BODY"===r.nodeName||"HTML"===r.nodeName?n=r:n.appendChild(r);else{if(!Fe&&!ke&&!Ie&&-1===e.indexOf("<"))return ie&&ze?ie.createHTML(e):e;if(n=Et(e),!n)return Fe?null:ze?ae:""}n&&Pe&&Tt(n.firstChild);const c=_t(Ye?e:n);for(;i=c.nextNode();)St(i)||(i.content instanceof s&&Lt(i.content),Ct(i));if(Ye)return e;if(Fe){if(He)for(l=se.call(n.ownerDocument);n.firstChild;)l.appendChild(n.firstChild);else l=n;return(Se.shadowroot||Se.shadowrootmode)&&(l=me.call(a,l,!0)),l}let m=Ie?n.outerHTML:n.innerHTML;return Ie&&Ne["!doctype"]&&n.ownerDocument&&n.ownerDocument.doctype&&n.ownerDocument.doctype.name&&_(q,n.ownerDocument.doctype.name)&&(m="<!DOCTYPE "+n.ownerDocument.doctype.name+">\n"+m),ke&&u([fe,de,he],(e=>{m=g(m,e," ")})),ie&&ze?ie.createHTML(m):m},o.setConfig=function(){mt(arguments.length>0&&void 0!==arguments[0]?arguments[0]:{}),Ue=!0},o.clearConfig=function(){ct=null,Ue=!1},o.isValidAttribute=function(e,t,n){ct||mt({});const o=lt(e),r=lt(t);return Rt(o,r,n)},o.addHook=function(e,t){"function"==typeof t&&(pe[e]=pe[e]||[],p(pe[e],t))},o.removeHook=function(e){if(pe[e])return m(pe[e])},o.removeHooks=function(e){pe[e]&&(pe[e]=[])},o.removeAllHooks=function(){pe={}},o}();return ne}));
//# sourceMappingURL=purify.min.js.map</script>
<style>
:root{
  --paper:#F3F7FF; --surface:rgba(255,255,255,.80); --solid:#FFFFFF; --ink:#1A2342; --muted:#66748F;
  --line:#DCE5F5; --soft:#EEF3FC; --focus:#3D7BF7; --bad:#C2413A; --ok:#25835A; --gold:#B7791F; --gold-bg:#FBF3E2;
  --grad:linear-gradient(115deg,#3D7BF7 0%,#6B6CF6 52%,#9F7CF0 100%);
  --bg:radial-gradient(1100px 620px at 8% -12%,rgba(79,141,255,.20),transparent 62%),
       radial-gradient(900px 560px at 102% -6%,rgba(164,124,242,.17),transparent 58%),
       radial-gradient(900px 700px at 50% 120%,rgba(110,170,255,.12),transparent 60%),
       linear-gradient(180deg,#F7FAFF 0%,#EDF3FE 100%);
  --shadow:0 1px 2px rgba(40,70,140,.05),0 14px 36px -20px rgba(50,90,190,.32);
  --ui:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  --read:"Iowan Old Style","Palatino Linotype",Palatino,"Songti SC","Source Han Serif SC","Noto Serif CJK SC",serif;
  --mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace;
}
@media (prefers-color-scheme:dark){:root{
  --paper:#0D1322; --surface:rgba(22,30,52,.74); --solid:#161E33; --ink:#E4EAF8; --muted:#8D9AB7;
  --line:#26324E; --soft:#1C2642; --focus:#86A9FF; --bad:#EA6E64; --ok:#5DC490; --gold:#E3B55B; --gold-bg:#3A3020;
  --grad:linear-gradient(115deg,#5B92FF 0%,#7E7CFA 52%,#B08CF6 100%);
  --bg:radial-gradient(1100px 620px at 8% -12%,rgba(70,120,255,.26),transparent 62%),
       radial-gradient(900px 560px at 102% -6%,rgba(150,110,240,.22),transparent 58%),
       linear-gradient(180deg,#0E1527 0%,#0B1120 100%);
  --shadow:0 1px 2px rgba(0,0,0,.35),0 16px 40px -20px rgba(0,0,0,.7);
}}
*{box-sizing:border-box}
html.lock{overflow:hidden}
body{margin:0;min-height:100vh;background:var(--bg);background-attachment:fixed;color:var(--ink);font:14px/1.55 var(--ui);-webkit-font-smoothing:antialiased}
button,input,select,textarea{font:inherit;color:inherit}
:focus-visible{outline:2px solid var(--focus);outline-offset:2px;border-radius:6px}
[hidden]{display:none!important}
.wrap{max-width:1480px;margin:0 auto;padding:0 28px}
.sp{flex:1}

/* Top bar */
.top{position:sticky;top:0;z-index:30;background:color-mix(in srgb,var(--paper) 62%,transparent);backdrop-filter:saturate(1.4) blur(10px);-webkit-backdrop-filter:saturate(1.4) blur(10px);border-bottom:1px solid var(--line)}
.top .wrap{display:flex;align-items:center;gap:26px;height:56px}
.brand{display:flex;align-items:center;gap:10px;font-weight:650;font-size:16px;letter-spacing:-.01em}
.logo{display:inline-flex;width:26px;height:26px;filter:drop-shadow(0 3px 8px rgba(80,110,240,.35))}
.logo svg{width:100%;height:100%}
.word{background:var(--grad);-webkit-background-clip:text;background-clip:text;color:transparent}
nav{display:flex;gap:2px}
nav button{border:0;background:none;padding:6px 12px;border-radius:8px;color:var(--muted);cursor:pointer}
nav button:hover{color:var(--ink)}
nav button.on{background:var(--solid);color:var(--ink);font-weight:600;box-shadow:0 0 0 1px var(--line),0 4px 12px -8px rgba(60,100,220,.45)}
#conn{color:var(--bad);font-size:12.5px}
.langsw{display:inline-flex;padding:2px;border-radius:9px;background:color-mix(in srgb,var(--soft) 80%,transparent);border:1px solid var(--line)}
.langsw button{border:0;background:none;padding:3px 10px;border-radius:7px;font-size:12.5px;color:var(--muted);cursor:pointer}
.langsw button.on{background:var(--solid);color:var(--ink);font-weight:600;box-shadow:0 1px 3px rgba(40,70,140,.15)}

/* Buttons */
.btn{border:1px solid var(--line);background:var(--surface);border-radius:8px;padding:6px 14px;cursor:pointer;white-space:nowrap}
.btn:hover{border-color:color-mix(in srgb,var(--ink) 30%,var(--line))}
.btn:disabled{opacity:.45;cursor:default}
.btn.sm{padding:3px 10px;font-size:12.5px;border-radius:7px}
.btn.ghost{background:transparent}
.btn.primary{background:var(--grad);color:#fff;border-color:transparent;font-weight:600;box-shadow:0 8px 20px -10px rgba(77,105,240,.75)}
.btn.primary:hover{border-color:transparent;filter:brightness(1.06)}
.btn.on{background:var(--gold-bg);border-color:var(--gold);color:var(--gold)}
.ib{display:inline-grid;place-items:center;width:28px;height:28px;border:0;background:none;border-radius:7px;color:var(--muted);cursor:pointer}
.ib:hover{background:var(--soft);color:var(--ink)}
.ib[aria-pressed="true"]{background:var(--soft);color:var(--ink)}
.chip{display:inline-block;padding:1px 9px;border-radius:999px;background:var(--soft);font-size:12px;color:var(--muted)}
.chip.win{background:var(--gold-bg);color:var(--gold)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--c);flex:none}
input.field,select.field{border:1px solid var(--line);background:var(--solid);border-radius:8px;padding:6px 10px;min-width:0}

/* Composer */
.composer{margin:26px 0 18px;background:var(--surface);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);border:1px solid var(--line);border-radius:18px;box-shadow:var(--shadow);padding:16px 16px 14px;transition:box-shadow .2s,border-color .2s}
.composer:focus-within{border-color:color-mix(in srgb,var(--focus) 45%,var(--line));box-shadow:0 0 0 4px color-mix(in srgb,var(--focus) 12%,transparent),0 18px 44px -22px rgba(70,100,230,.55)}
.cin{display:flex;gap:12px;align-items:flex-end}
#prompt{flex:1;border:0;outline:0;resize:none;background:transparent;font-size:16px;line-height:1.65;min-height:54px;max-height:40vh;padding:2px 4px}
#prompt::placeholder{color:var(--muted)}
.cin .btn.primary{padding:8px 22px;border-radius:10px}
.lanes{display:grid;gap:14px;margin-top:12px}
.lane{display:flex;align-items:center;gap:6px;padding:5px 6px 5px 4px;border-radius:11px;background:color-mix(in srgb,var(--soft) 85%,transparent);border:1px solid transparent;min-width:0}
.lane.off{background:transparent;border-color:var(--line);border-style:dashed}
.lane.off .lsw,.lane.off select{opacity:.5}
.lsw{display:flex;align-items:center;gap:8px;border:0;background:none;padding:4px 8px;border-radius:7px;cursor:pointer;font-weight:600}
.lsw .box{width:15px;height:15px;border-radius:4px;border:1.5px solid var(--c);display:grid;place-items:center}
.lane:not(.off) .lsw .box{background:var(--c)}
.lane:not(.off) .lsw .box::after{content:"";width:7px;height:4px;border:2px solid #fff;border-top:0;border-right:0;transform:rotate(-45deg) translate(1px,-1px)}
.lane select{flex:1;min-width:0;border:0;background:transparent;color:var(--muted);padding:4px 6px;border-radius:7px;cursor:pointer;text-overflow:ellipsis}
.lane select.eff{flex:none;border-left:1px solid var(--line);border-radius:0 7px 7px 0;padding-left:10px}
.lane select.eff.set,.lane select.mdl.set{color:var(--ink)}
.lane select:hover{background:var(--solid);color:var(--ink)}
.copts{display:flex;gap:10px;align-items:center;margin-top:10px;color:var(--muted);font-size:12.5px}
.copts .field{font-size:12.5px;padding:4px 9px}
#tag{width:170px}#cwd{flex:1;max-width:420px}
kbd{font:11.5px var(--ui);border:1px solid var(--line);border-bottom-width:2px;border-radius:4px;padding:0 5px;background:var(--solid)}

/* Feed */
.feedhead{display:flex;align-items:center;gap:10px;margin:6px 2px 10px;color:var(--muted);font-size:13px}
.feedhead h2{font-size:13px;font-weight:500;margin:0}
#empty{padding:56px 20px;text-align:center;color:var(--muted)}
.round{background:var(--surface);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);border:1px solid var(--line);border-radius:16px;margin-bottom:10px;transition:box-shadow .2s}
.round.open{box-shadow:var(--shadow)}
.round.running{position:relative}
.round.running::after{content:"";position:absolute;left:16px;right:16px;top:0;height:2px;border-radius:2px;background:var(--grad);background-size:200% 100%;animation:flow 1.6s linear infinite}
@keyframes flow{to{background-position:-200% 0}}
.rh{display:grid;grid-template-columns:auto minmax(0,1fr) auto auto auto;align-items:center;gap:14px;padding:12px 16px 12px 12px;cursor:pointer;border-radius:14px}
.rh:hover .rq{color:var(--ink)}
.chev{display:grid;place-items:center;width:24px;height:24px;color:var(--muted);transition:transform .18s}
.round.open>.rh .chev{transform:rotate(90deg)}
.rq{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:14.5px;color:color-mix(in srgb,var(--ink) 85%,var(--muted))}
.round.open .rq{white-space:pre-wrap;overflow:visible;font-size:15.5px;font-weight:600;color:var(--ink);line-height:1.6}
.lanebar{display:flex;gap:3px}
.lanebar i{width:16px;height:6px;border-radius:3px;background:var(--line)}
.lanebar i.run{background:color-mix(in srgb,var(--c) 50%,var(--line));animation:pulse 1.2s ease-in-out infinite}
.lanebar i.ok{background:var(--c)}
.lanebar i.bad{background:repeating-linear-gradient(135deg,var(--bad) 0 2px,transparent 2px 4px);box-shadow:inset 0 0 0 1px var(--bad)}
@keyframes pulse{50%{opacity:.35}}
.rmeta{display:flex;gap:8px;align-items:center;justify-content:flex-end;min-width:250px;color:var(--muted);font-size:12.5px;white-space:nowrap;font-variant-numeric:tabular-nums}
.ract{display:flex;gap:6px;justify-content:flex-end;min-width:100px}
.round:not(.open) .ract .rerun{visibility:hidden}
.round:not(.open) .rh:hover .ract .rerun,.round:not(.open) .rh:focus-within .ract .rerun{visibility:visible}
.rbody{padding:2px 14px 14px}
.cols{display:grid;gap:14px}
.rfoot{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:12px;color:var(--muted);font-size:12.5px}
.turn+.turn{border-top:1px dashed var(--line);margin-top:14px;padding-top:12px}
.th2{display:flex;gap:8px;align-items:center;padding:2px 2px 10px;cursor:pointer;color:var(--muted);font-size:13.5px;border-radius:8px}
.round:not(.multi) .th2{display:none}
.th2 .tn{flex:none;font-size:12px;padding:1px 8px;border-radius:999px;background:var(--soft)}
.th2 .tq{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.turn:not(.folded) .th2 .tq{white-space:pre-wrap;color:var(--ink);font-weight:600}
.turn:not(.folded) .th2 .chev{transform:rotate(90deg)}
.turn.folded .tbody{display:none}
.turn.folded .th2{padding-bottom:2px}
.chev.sm{width:18px;height:18px}
.follow{display:flex;gap:10px;align-items:flex-end;margin-top:16px;padding:8px 8px 8px 14px;border:1px solid var(--line);border-radius:14px;background:var(--solid);transition:box-shadow .2s,border-color .2s}
.follow:focus-within{border-color:color-mix(in srgb,var(--focus) 45%,var(--line));box-shadow:0 0 0 4px color-mix(in srgb,var(--focus) 10%,transparent)}
.fq{flex:1;border:0;outline:0;resize:none;background:transparent;font-size:14.5px;line-height:1.6;padding:4px 0;max-height:30vh}
.fhint{display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;margin:6px 4px 0;color:var(--muted);font-size:12px}
.fhint .sp{flex:1}
.fshare{display:inline-flex;align-items:center;gap:5px;color:var(--ink);cursor:pointer;font-size:12.5px}
.fshare input{margin:0}
.chip.peer{color:var(--muted)}
.attbtn{width:36px;height:36px;border-radius:10px}
.attbtn svg{width:18px;height:18px}
.atts{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}
.atts:empty{display:none}
.att{display:inline-flex;align-items:center;gap:7px;max-width:340px;padding:4px 6px 4px 8px;border-radius:9px;border:1px solid var(--line);background:var(--solid);font-size:12.5px}
.att .ak{flex:none;font-size:10.5px;font-weight:700;letter-spacing:.02em;padding:1px 5px;border-radius:5px;background:var(--soft);color:var(--muted)}
.att .an{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--ink)}
.att .as{flex:none;color:var(--muted);font-size:11.5px}
.att.err{border-color:var(--bad)}.att.err .as{color:var(--bad)}
.att.up .as::after{content:"…";animation:pulse 1.2s infinite}
.att .ax{flex:none;border:0;background:none;color:var(--muted);cursor:pointer;font-size:15px;line-height:1;padding:0 3px;border-radius:5px}
.att .ax:hover{background:var(--soft);color:var(--ink)}
a.att{text-decoration:none}a.att:hover{border-color:var(--focus)}
.tatts{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 12px}
.composer.drop,.follow.drop{outline:2px dashed var(--focus);outline-offset:3px}
.chatopt{display:flex;align-items:center;gap:5px;padding:4px 10px;border-radius:9px;background:color-mix(in srgb,var(--soft) 85%,transparent);color:var(--ink);cursor:pointer;white-space:nowrap}
.chip.chat{background:color-mix(in srgb,var(--focus) 12%,transparent);color:var(--focus)}
.judgeopt{display:flex;align-items:center;gap:6px;padding:2px 4px 2px 10px;border-radius:9px;background:color-mix(in srgb,var(--soft) 85%,transparent)}
.judgeopt select{border:0;background:transparent;color:var(--muted);padding:3px 4px;border-radius:6px;font-size:12.5px;cursor:pointer}
.judgeopt label{display:flex;align-items:center;gap:4px;cursor:pointer;color:var(--ink)}
#gomenu{position:fixed;z-index:60;min-width:230px;max-width:320px;padding:5px;border-radius:12px;background:var(--paper);
  border:1px solid var(--line);box-shadow:0 18px 40px -18px rgba(30,50,110,.45)}
#gomenu button{display:block;width:100%;text-align:left;border:0;background:none;padding:8px 10px;border-radius:8px;font:inherit;font-size:13px;color:var(--ink);cursor:pointer}
#gomenu button:hover,#gomenu button:focus-visible{background:var(--soft);outline:none}
#gomenu p{margin:4px 10px 6px;color:var(--muted);font-size:11.5px;line-height:1.5}
#toast{white-space:pre-line}
#ppBtn{display:inline-flex;align-items:center;gap:6px;background:#1E3A8A;border-color:#1E3A8A;color:#fff;font-weight:600;
  box-shadow:0 6px 16px -10px rgba(30,58,138,.8)}
#ppBtn:hover{background:#1E40AF;border-color:#1E40AF}
#ppBtn[aria-expanded="true"]{background:#172554;border-color:#172554}
#ppBtn:focus-visible{outline:2px solid var(--focus);outline-offset:2px}
@media (prefers-color-scheme:dark){#ppBtn{background:#2848B0;border-color:#2848B0}#ppBtn:hover{background:#3257C8;border-color:#3257C8}
  #ppBtn[aria-expanded="true"]{background:#1E3A8A;border-color:#1E3A8A}}
#pp{position:fixed;top:0;right:0;bottom:0;width:360px;max-width:92vw;z-index:40;display:flex;flex-direction:column;
  background:var(--paper);border-left:1px solid var(--line);box-shadow:-18px 0 40px -28px rgba(40,70,140,.45);
  transform:translateX(100%);visibility:hidden;transition:transform .22s ease,visibility 0s linear .22s}
body.ppo #pp{transform:none;visibility:visible;transition:transform .22s ease}
@media (min-width:1200px){body.ppo{padding-right:360px}body.ppo #pp{box-shadow:none}}
@media (prefers-reduced-motion:reduce){#pp,body.ppo #pp{transition:none}}
.pph{display:flex;align-items:center;gap:8px;padding:0 12px 0 16px;height:56px;border-bottom:1px solid var(--line);flex:none}
.pph h2{margin:0;font-size:15px;font-weight:650}
.ppn{color:var(--muted);font-size:12.5px}
.ppbar{display:flex;gap:8px;padding:12px 16px 0;flex:none}
.ppbar input{flex:1;font-size:13px}
.ppcats{display:flex;flex-wrap:wrap;gap:6px;padding:10px 16px 0;flex:none}
.ppcats:empty{display:none}
.ppcats button{border:1px solid var(--line);background:none;border-radius:999px;padding:2px 10px;font-size:12px;color:var(--muted);cursor:pointer}
.ppcats button[aria-pressed="true"]{background:var(--ink);border-color:var(--ink);color:var(--paper)}
.pplist{flex:1;overflow:auto;padding:10px 10px 4px;display:flex;flex-direction:column;gap:2px}
.pi{position:relative;border-radius:10px}
.pi:hover,.pi:focus-within{background:var(--soft)}
.pib{display:block;width:100%;text-align:left;border:0;background:none;padding:9px 10px 10px;border-radius:10px;cursor:pointer;color:var(--ink);font:inherit}
.pib:focus-visible{outline:2px solid var(--focus);outline-offset:-2px}
.pit{display:flex;align-items:center;gap:6px;font-weight:600;font-size:13.5px;padding-right:84px}
.pit .pin{color:var(--gold);flex:none}
.pit .pin svg{fill:currentColor}
.pic{font-weight:400;font-size:11.5px;color:var(--muted);border:1px solid var(--line);border-radius:999px;padding:0 7px;flex:none}
.pip{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;margin-top:3px;color:var(--muted);font-size:12.5px;line-height:1.5;white-space:pre-line}
.pip mark{background:color-mix(in srgb,var(--focus) 22%,transparent);color:inherit;border-radius:3px;padding:0 2px}
.pia{position:absolute;top:5px;right:6px;display:flex;gap:0;opacity:0;transition:opacity .12s}
.pi:hover .pia,.pi:focus-within .pia{opacity:1}
.pia .ib{width:26px;height:26px}
.pia .ib.on{color:var(--gold)}.pia .ib.on svg{fill:currentColor}
.pia .ib.danger{color:var(--bad);width:auto;padding:0 7px;font-size:12px}
.ppempty{padding:28px 14px;text-align:center;color:var(--muted);font-size:13px}
.ppform{flex:1;display:flex;flex-direction:column;gap:10px;padding:14px 16px;overflow:auto}
.ppform label{display:flex;flex-direction:column;gap:4px;font-size:12.5px;color:var(--muted)}
.ppform label.grow{flex:1}
.ppform .field{font:13.5px/1.55 var(--ui);color:var(--ink)}
.ppform textarea{flex:1;min-height:180px;resize:vertical}
.ppfa{display:flex;justify-content:flex-end;gap:8px}
.pphint{margin:0;color:var(--muted);font-size:12px;line-height:1.55}
.pphelp{padding:10px 16px 4px;border-top:1px solid var(--line);flex:none}
.ppfoot{padding:0 10px 10px;flex:none}
.ppfoot button{border:0;background:none;color:var(--muted);font-size:12px;padding:4px 6px;border-radius:6px;cursor:pointer;text-decoration:underline;text-underline-offset:2px}
.ppfoot button:hover{color:var(--ink)}
.dis{margin-top:14px;border:1px solid var(--line);border-radius:12px;background:var(--solid)}
.dis>summary{display:flex;align-items:center;gap:10px;padding:10px 14px;cursor:pointer;list-style:none;font-size:13.5px;font-weight:600;color:var(--ink)}
.dis>summary::-webkit-details-marker{display:none}
.dis>summary .chev{transition:transform .2s}.dis[open]>summary .chev{transform:rotate(90deg)}
.dis>summary .dsub{font-weight:400;color:var(--muted);font-size:12.5px}
.dbody{padding:2px 14px 14px;display:grid;gap:12px}
.dcons{margin:0;padding:10px 12px 10px 30px;border-radius:9px;background:color-mix(in srgb,var(--ok) 8%,transparent);font-size:13px;line-height:1.6}
.dcons b{display:block;margin-left:-18px;margin-bottom:2px;color:var(--ok);font-size:12.5px}
.dc{border-top:1px solid var(--line);padding-top:12px}
.dc:first-child{border-top:0;padding-top:0}
.dt{display:flex;gap:8px;align-items:baseline;font-size:13.5px;font-weight:600;line-height:1.5;margin-bottom:8px}
.dk{flex:none;font-size:11px;font-weight:700;padding:1px 7px;border-radius:6px}
.dk.fact{background:color-mix(in srgb,var(--bad) 13%,transparent);color:var(--bad)}
.dk.advice{background:var(--gold-bg);color:var(--gold)}
.dk.emphasis{background:var(--soft);color:var(--muted)}
.dp{display:grid;gap:10px}
.dp>div{padding:8px 10px;border-radius:9px;background:color-mix(in srgb,var(--soft) 60%,transparent);border-left:3px solid var(--c);font-size:13px;line-height:1.55}
.dp>div.nm{color:var(--muted)}
.dp b{display:block;font-size:12px;margin-bottom:2px;color:var(--ink)}
.dv{margin-top:8px;font-size:12.5px;line-height:1.6;color:var(--muted)}
.dv b{color:var(--ink);font-weight:600}
@media (max-width:760px){.dp{grid-template-columns:1fr!important}}
.jd{padding:7px 12px 8px;font-size:12.5px;line-height:1.6;color:var(--muted);border-top:1px dashed var(--line);background:color-mix(in srgb,var(--soft) 55%,transparent)}
.jd b{color:var(--ink);margin-right:6px}
.jd .jx{font-size:11.5px;margin-left:6px;opacity:.85}
.jres{order:10;flex:1 1 100%;font-size:13px;line-height:1.7;color:var(--muted);white-space:normal;word-break:break-word}
.jres:empty{display:none}
.jres b{color:var(--ink)}
.jres.err{color:var(--bad)}
.jres .agree{color:var(--ok);margin-left:6px}
#sjudge{margin-top:22px}
#sjudge h3{font-size:14px;margin:0 0 10px}

/* Answer column */
.col{position:relative;display:flex;flex-direction:column;min-width:0;border:1px solid var(--line);border-radius:12px;background:var(--solid);overflow:hidden}
.col::before{content:"";position:absolute;inset:0 0 auto;height:2px;background:var(--c)}
.col.won{border-color:var(--gold);box-shadow:0 0 0 1px var(--gold)}
.ch{display:flex;align-items:center;gap:8px;padding:10px 8px 10px 14px;border-bottom:1px solid var(--line)}
.ch b{font-size:14.5px}
.mchip{font-size:12px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;flex:0 1 auto}
.state{font-size:12px;padding:1px 9px;border-radius:999px;white-space:nowrap;background:var(--soft);color:var(--muted)}
.state.run{color:var(--focus);background:color-mix(in srgb,var(--focus) 12%,transparent)}
.state.ok{color:var(--ok);background:color-mix(in srgb,var(--ok) 12%,transparent)}
.state.warn{color:var(--gold);background:var(--gold-bg)}
.state.bad{color:var(--bad);background:color-mix(in srgb,var(--bad) 12%,transparent)}
.sdetail{font-size:11.5px;color:var(--muted);margin-top:3px;line-height:1.4;word-break:break-word}
.lhealth{font-size:11px;padding:1px 7px;border-radius:999px;border:0;cursor:pointer;white-space:nowrap;flex:none;font-weight:500}
.lhealth.bad{color:var(--bad);background:color-mix(in srgb,var(--bad) 12%,transparent)}
.lhealth.warn{color:var(--gold);background:var(--gold-bg)}
.ph .btn{margin:0 4px 0 2px;vertical-align:baseline}
.tm{font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums;min-width:3.2em;text-align:right}
.body{flex:1;padding:8px 20px 14px;max-height:min(60vh,620px);overflow:auto;overscroll-behavior:contain;min-height:150px}
.col.full .body{max-height:none}
.more{display:none;border:0;border-top:1px solid var(--line);background:var(--soft);color:var(--muted);padding:7px;font-size:12.5px;cursor:pointer}
.more:hover{color:var(--ink)}
.col.overflow .more{display:block}
.cf{display:flex;align-items:center;gap:8px;padding:8px 10px 8px 12px;border-top:1px solid var(--line)}
.stars{display:flex}
.star{border:0;background:none;padding:0 1px;font-size:17px;line-height:1;color:var(--line);cursor:pointer}
.star.on{color:var(--gold)}
.note{flex:1;min-width:0;border:0;background:transparent;font-size:12.5px;padding:4px 6px;border-radius:6px}
.note:hover,.note:focus{background:var(--soft);outline:0}
.log{padding:0 14px 8px;font-size:12px;color:var(--muted)}
.log summary{cursor:pointer;padding:4px 0}
.log pre{white-space:pre-wrap;max-height:220px;overflow:auto;margin:4px 0;font:11.5px/1.5 var(--mono);background:var(--soft);padding:8px 10px;border-radius:7px}
.ph{color:var(--muted);font-size:13.5px;margin:12px 0}
.ph a{color:var(--focus)}
.thinking::after{content:"…";animation:pulse 1.2s infinite}

/* Answer formatting */
.md{font:15.5px/1.85 var(--read);word-break:break-word}
.md>:first-child{margin-top:8px}
.md h1,.md h2,.md h3,.md h4{line-height:1.4;margin:1.2em 0 .5em}
.md h1{font-size:1.3em}.md h2{font-size:1.18em}.md h3{font-size:1.06em}
.md p,.md ul,.md ol{margin:.6em 0}
.md li{margin:.2em 0}
.md blockquote{margin:.8em 0;padding:.1em 1em;border-left:3px solid var(--line);color:var(--muted)}
.md code{font:.86em var(--mono);background:var(--soft);padding:.1em .35em;border-radius:4px}
.md pre{position:relative;background:var(--soft);padding:12px 14px;border-radius:8px;overflow:auto;font:12.5px/1.6 var(--mono)}
.md pre code{background:none;padding:0;font-size:inherit}
.md table{border-collapse:collapse;font:13.5px/1.6 var(--ui);margin:.8em 0;display:block;overflow:auto}
.md th,.md td{border:1px solid var(--line);padding:5px 10px;text-align:left}
.md th{background:var(--soft)}
.md hr{border:0;border-top:1px solid var(--line);margin:1.4em 0}
.md a{color:var(--focus)}
.pcopy{position:absolute;top:6px;right:6px;border:1px solid var(--line);background:var(--solid);border-radius:6px;font:11.5px var(--ui);padding:1px 8px;cursor:pointer;opacity:0;transition:opacity .15s}
.md pre:hover .pcopy,.pcopy:focus{opacity:1}
.rawtxt{white-space:pre-wrap;font:12.5px/1.65 var(--mono);background:var(--soft);padding:12px;border-radius:8px}

/* Reader mode */
#reader{position:fixed;inset:0;z-index:50;background:color-mix(in srgb,#14204a 38%,transparent);backdrop-filter:blur(3px);-webkit-backdrop-filter:blur(3px);display:flex;justify-content:center;padding:24px;animation:fade .15s}
@keyframes fade{from{opacity:0}}
.rp{width:min(980px,100%);max-height:100%;display:flex;flex-direction:column;background:var(--solid);border-radius:16px;box-shadow:0 30px 80px -20px rgba(0,0,0,.45);overflow:hidden}
.rph{display:flex;align-items:center;gap:6px;padding:10px 10px 10px 14px;border-bottom:1px solid var(--line)}
.rtab{display:flex;align-items:center;gap:8px;border:0;background:none;padding:6px 12px;border-radius:8px;cursor:pointer;color:var(--muted)}
.rtab small{font-size:11.5px;opacity:.8}
.rtab.on{background:var(--soft);color:var(--ink);font-weight:600}
#rq{padding:14px 56px 0;color:var(--muted);font-size:13.5px;white-space:pre-wrap;max-height:5.5em;overflow:auto}
#rdoc{overflow:auto;padding:12px 56px 64px;outline:0}
#rdoc .md{font-size:17.5px;line-height:1.95;max-width:40em;margin:0 auto}
#rdoc .ph,#rdoc .rawtxt{max-width:46em;margin-left:auto;margin-right:auto}
.rhint{color:var(--muted);font-size:12px;padding:0 8px}

/* Other pages */
.page{padding:26px 0 60px}
.bar{display:flex;gap:10px;align-items:center;margin-bottom:14px}
.list{list-style:none;padding:0;margin:0;background:var(--surface);border:1px solid var(--line);border-radius:14px;overflow:hidden}
.hitem{display:flex;gap:16px;align-items:center;padding:12px 16px;border-top:1px solid var(--line)}
.hitem:first-child{border-top:0}
.hq{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hmain{flex:1;min-width:0}
.hmeta{display:flex;gap:8px;align-items:center;color:var(--muted);font-size:12.5px;margin-top:3px}
.hact{display:flex;gap:6px}
table.grid{width:100%;border-collapse:collapse;background:var(--surface);border:1px solid var(--line);border-radius:14px;overflow:hidden}
.grid th,.grid td{padding:11px 14px;border-top:1px solid var(--line);text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
.grid th{border-top:0;color:var(--muted);font-weight:500;font-size:12.5px;background:var(--soft)}
.grid th:first-child,.grid td:first-child{text-align:left}
.grid td.tool{font-weight:600;white-space:nowrap}
.grid td.tool .dot{display:inline-block;margin-right:8px;vertical-align:1px}
.grid td.tool small{margin-left:6px}
.grid td.tool small{font-weight:400;color:var(--muted)}
.meter{display:inline-block;width:64px;height:6px;border-radius:3px;background:var(--soft);margin-left:8px;vertical-align:middle;overflow:hidden}
.meter i{display:block;height:100%;background:var(--gold)}
.grid.env td{text-align:left;white-space:normal}
.grid.env td.path{font:12px var(--mono);color:var(--muted);word-break:break-all}
.hint{font-size:12px;color:var(--muted);margin-top:4px}
.joblog{white-space:pre-wrap;background:var(--solid);border:1px solid var(--line);padding:12px;border-radius:10px;max-height:280px;overflow:auto;font:12px/1.55 var(--mono)}
.note-s{color:var(--muted);font-size:12.5px;margin-top:12px}
#toast{position:fixed;left:50%;bottom:28px;transform:translateX(-50%);background:var(--ink);color:var(--solid);padding:9px 16px;border-radius:10px;font-size:13px;z-index:60;box-shadow:var(--shadow);max-width:80vw}

@media (max-width:900px){
  .wrap{padding:0 14px}.top .wrap{gap:12px}
  .lanes,.cols{grid-template-columns:1fr!important}
  .rh{grid-template-columns:auto minmax(0,1fr) auto;row-gap:6px}
  .rmeta,.ract{grid-column:2/-1;min-width:0;justify-content:flex-start}
  #rq,#rdoc{padding-left:20px;padding-right:20px}
}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style>
<style id="studioStyle" media="not all">
/* Studio theme, enabled only with ?ui=studio */
:root{
  color-scheme:light;--paper:#f5f8fe;--bg:var(--paper);--surface:#fff;--solid:#fff;--ink:#101a34;
  --muted:#596781;--line:#dce4f0;--edge:#ccd7e9;--soft:#f2f5fc;--focus:#305af6;--ok:#13845a;
  --grad:linear-gradient(112deg,#2853f2,#416cff);--read:var(--ui);
  --shadow:0 8px 24px -10px #1f458824,0 2px 4px #1f458804;
  --bad:#bb3838;--gold:#986512;--gold-bg:#fff4d9;--blend:multiply;--filter:none;
  --gap:clamp(20px,2.4vw,38px);
}
:root.night{
  color-scheme:dark;--paper:#0e1422;--surface:#171f30;--solid:#171f30;--ink:#ecf2ff;--muted:#acb9d3;
  --line:#2b3851;--edge:#384866;--soft:#202c43;--focus:#8aaaff;--ok:#57dba7;--bad:#ff8383;
  --gold:#ffca63;--gold-bg:#493718;--shadow:0 8px 22px #02091742;--blend:screen;
  --filter:invert(1) hue-rotate(180deg) brightness(1.5)
}
*{accent-color:#345ffc}
body{container:workspace / inline-size;min-height:100dvh}
.wrap{max-width:1580px;padding:0 var(--gap)}
.top{background:var(--solid);backdrop-filter:none}
.top .wrap{height:66px;gap:16px}
.brand{font-size:26px;font-weight:750;letter-spacing:-.65px;white-space:nowrap;gap:12px}
.word{background:none;color:var(--ink)}
.logo{width:32px;height:32px;color:var(--focus);filter:none}
nav{height:100%;gap:clamp(8px,1.65vw,28px);margin-left:clamp(8px,2vw,32px)}
nav button,#ppBtn,#quit,.langsw button,#theme{display:inline-flex;align-items:center;justify-content:center;background:none;color:var(--ink);border:none;gap:9px;font-size:15px;font-weight:500;padding:0 10px}
nav button{position:relative;white-space:nowrap}
nav button.on{background:none;box-shadow:none;color:var(--focus);font-weight:650}
nav button.on:after{content:"";position:absolute;inset:auto 0 -1px;height:3px;background:var(--focus);border-radius:4px 4px 0 0}
#ppBtn,#ppBtn:hover,#ppBtn[aria-expanded=true]{box-shadow:none;border:none}
#ppBtn:hover,#ppBtn[aria-expanded=true],#quit:hover,#theme:hover,nav button:hover,.langsw button.on,.langsw button:hover,.ch .ib:hover{color:var(--focus);background:var(--soft)}
#ppBtn{height:36px}
.ppico{display:flex}.ppico svg{width:20px;height:20px;stroke-width:1.24}
.langsw{background:none;border:none;border-left:1px solid var(--edge);border-radius:0;padding:0 0 0 16px;gap:3px}
.langsw button{padding:3px 10px;border-radius:14px;font-size:13px}
.langsw button.on{box-shadow:none}
#theme,#quit{width:32px;height:34px;padding:0;flex:none}
#conn:not([hidden]){position:absolute;top:100%;left:0;background:var(--gold-bg);width:100%;text-align:center;padding:4px}
h1{position:relative;display:flex;align-items:center;height:98px;font-size:35px;letter-spacing:-.035em;margin:0;padding:0 0 0 10px;font-weight:710}
h1:after{content:"";position:absolute;right:calc(0px - var(--gap));top:0;height:100%;width:67%;pointer-events:none;
 background:url("data:image/webp;base64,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") right 43% / 100% 272% no-repeat;mix-blend-mode:var(--blend);filter:var(--filter)}
.composer,.round{backdrop-filter:none;-webkit-backdrop-filter:none}
.composer,.composer:focus-within{margin:0;padding:14px 15px 12px;box-shadow:var(--shadow);border-color:var(--line);border-radius:16px}
#prompt{display:block;width:100%;border:1px solid var(--edge);border-radius:11px;min-height:96px;padding:12px 16px;font-size:17px;transition:border-color .2s}
#prompt:focus{border-color:color-mix(in srgb,var(--focus) 43%,var(--edge))}
#prompt::placeholder{color:color-mix(in srgb,var(--muted) 83%,var(--solid))}
.cin{padding:9px 0;border-bottom:1px solid var(--line);align-items:center;gap:10px}
.cin #attBtn{color:var(--ink);width:32px;flex:none}
#attBtn svg{width:20px;height:20px}
.inlineField{display:flex;align-items:center;gap:7px;padding-left:15px;border-left:1px solid var(--line);min-width:0;height:20px}
.inlineField svg{flex:none}
.inlineField .field{padding:4px 1px;border:0;background:none;cursor:text;font-weight:500}
.inlineField input::placeholder{color:var(--ink);opacity:1}
.inlineField:focus-within{color:var(--focus)}
#tag{width:7em}#cwd{width:clamp(140px,26vw,400px)}
#tag:placeholder-shown:not(:focus){width:4em}
.shortcut{margin-left:auto;background:var(--soft);font-size:13px;color:var(--muted);border:1px solid var(--line);border-radius:8px;padding:4px 9px;white-space:nowrap}
.cin .btn.primary{border:0;padding:0 19px;height:38px;border-radius:9px;font-size:15px;display:flex;gap:9px;align-items:center}
.lanes{gap:12px;margin:10px 0;grid-template-columns:repeat(auto-fit,minmax(min(100%,272px),1fr))!important}
.lane{container-type:inline-size;display:grid;grid-template-columns:minmax(0,1.12fr) minmax(0,1fr);background:var(--solid);border-color:var(--line);gap:12px;padding:12px 14px 13px;position:relative;align-content:start}
.lsw{grid-column:1/-1;width:100%;min-width:0;gap:11px;font-weight:680;font-size:19px;line-height:1.35;letter-spacing:-.025em;text-align:left;padding:1px 3px;overflow-wrap:anywhere}
.toolMark{display:inline-flex;align-items:center;flex:none;color:var(--c)}
[data-t=claude] .toolMark,.col .toolMark{filter:saturate(1.25)}
.lsw .box{order:1;margin-left:auto;border-radius:20px;width:38px;height:22px;display:flex;align-items:center;flex:none;padding:3px;border:none;background:var(--edge);transition:background .16s}
.lane:not(.off) .lsw .box{background:#345ffc}
.lsw .box:after,.lane:not(.off) .lsw .box:after{content:"";width:16px;height:16px;background:white;border:0;border-radius:50%;transform:translateX(0);transition:transform .16s;box-shadow:0 1px 3px #0002}
.lane:not(.off) .lsw .box:after{transform:translateX(16px)}
.lsw:hover .box{box-shadow:0 0 0 4px var(--soft)}
.lane.off .lsw{opacity:1;color:var(--muted)}.lane.off select,.lane.off .toolMark{opacity:.7}
.lane .lhealth{grid-column:1/-1;justify-self:start;white-space:normal}
.lane select.mdl,.lane select.eff,.judgeopt select{width:100%;min-width:0;border:1px solid var(--edge);border-radius:8px;padding:6px 10px;height:35px;color:var(--ink);font-size:14px;background:var(--solid);text-overflow:ellipsis;
 appearance:none;padding-right:30px;
 background-image:linear-gradient(45deg,transparent 43%,var(--muted) 44% 65%,transparent 66%),linear-gradient(135deg,transparent 43%,var(--muted) 44% 65%,transparent 66%);
 background-size:6px 6px;background-position:right 16px center,right 11px center;background-repeat:no-repeat}
.lane select:hover,.judgeopt select:hover{background-color:var(--solid);border-color:var(--focus)}
.lane .mdl:last-child{grid-column:1/-1}
.copts,.judgeopt,.chatopt,.judgeopt label{background:none;padding:0;gap:9px;font-size:14px;flex-wrap:wrap}
.copts{padding:10px 8px 0;border-top:1px solid var(--line);gap:14px 20px}
.copts input,.chatopt input{width:17px;height:17px;margin:0;cursor:pointer}
.judgeopt{gap:18px;padding-left:20px;border-left:1px solid var(--line);border-radius:0}
.judgeopt select{width:auto;max-width:300px;min-width:205px;height:32px}
.feedhead{margin:22px 1px 13px}
.feedhead h2{font-size:24px;font-weight:680;letter-spacing:-.025em;color:var(--ink)}
#collapseAll,.rerun{border:none;color:var(--focus);font-size:14px;display:inline-flex;align-items:center;gap:7px;font-weight:550}
#collapseAll:hover,.rerun:hover{background:var(--soft)}
.round{border-radius:14px;margin-bottom:14px}
.rh{padding:15px 16px;gap:10px}
.rq{font-size:15px;overflow-wrap:anywhere}.round.open .rq{font-size:19px;font-weight:650}
.round.open:not(.running) .lanebar{visibility:hidden;width:0}
.rmeta,.ract{min-width:0}.rmeta{flex-wrap:wrap;font-size:13px}
.rmeta>span:empty{display:none}.rmeta .chip{max-width:150px;overflow:hidden;text-overflow:ellipsis}
.rbody{padding:0 11px 14px}
.cols{gap:12px}
.col:before{display:none}.col{container-type:inline-size;border-radius:11px}
.ch{padding:13px 0;margin:0 16px;gap:7px}
.ch b{font-size:18px;letter-spacing:-.025em;margin-right:2px}
.ch .toolMark{margin-right:4px}
.ch .ib{flex:none;padding:3px;width:24px;height:26px;color:var(--ink)}
.ch .ib svg{width:17px;height:17px}
.ch .state.ok{font-size:0;width:8px;height:8px;border-radius:100%;background:#1db16a;padding:0;flex:none}
.ch .tm{color:var(--muted);font-size:13px;min-width:0;margin-right:5px}
.ch .mchip{flex:1 1 auto}
.body{padding:6px 18px 16px}
.md{font:15.5px/1.7 var(--ui);overflow-wrap:anywhere}
.md h2,.md h3{font-size:1.19em;letter-spacing:-.015em}
.md ol,.md ul{padding-left:1.5em}.md li{margin:.45em 0;padding-left:2px}
.md img{max-width:100%;height:auto}
.md li::marker{font-weight:600}
.follow .fq{min-width:0}
.page{padding-top:0}.bar,.hmeta,.hact,.page .chatopt{flex-wrap:wrap}
.page .chatopt{white-space:normal}
.page .bar{gap:12px}
.tableWrap{overflow-x:auto;border-radius:12px}
.grid th,.grid td{padding:15px 16px}
.grid th{background:var(--soft);font-weight:580}
.grid tbody tr:hover td,.hitem:hover{background:color-mix(in srgb,var(--soft) 65%,var(--solid))}
#pp{background:var(--solid)}
.pph{height:66px}
.pph h2{font-size:18px}
#rtabs{min-width:0;overflow:auto;flex-wrap:nowrap!important}
.rtab{white-space:nowrap}.rph .ib{flex:none}
@container (max-width:485px){
 .ch b{font-size:18px}
 .ch .toolMark svg{width:27px;height:27px}

 .ch{flex-wrap:wrap;gap:5px;margin:0 12px;padding:10px 0 8px}

 .ch .mchip{order:2;flex:1 1 100%;padding-left:36px}
 .ch .ib{width:22px}.ch .tm{font-size:12px;margin:0}
 .body{padding:6px 14px 14px}
}
@container (max-width:345px){
 .ch b{font-size:15px}.ch .toolMark svg{width:23px;height:23px}.ch .toolMark{margin:0}.ch .ib{width:20px}
 .ch .mchip{padding-left:28px}
 .cf{flex-wrap:wrap}.cf .note{min-width:55px}
}
@container workspace (max-width:1150px){
 .top .wrap{gap:8px}.brand{font-size:21px;gap:8px}
 nav{gap:6px;margin-left:10px}nav button,#ppBtn{font-size:14px;gap:6px;padding:0 7px}
 .langsw{padding-left:7px}.langsw button{padding:4px 7px}

}
@container workspace (max-width:960px){
 .top .wrap{height:auto;flex-wrap:wrap;padding-top:10px;gap:6px}
 nav{order:10;flex:1 0 100%;margin:0;height:42px;justify-content:space-between}
 nav button{justify-content:center;flex:1;padding:0 3px}
 h1{height:76px;font-size:28px}
 .shortcut{display:none}#go{margin-left:auto}
 .lanes{grid-template-columns:repeat(auto-fit,minmax(min(100%,220px),1fr))!important}
 .lane{padding:9px;gap:7px}.lane select.mdl,.lane select.eff{font-size:13px;padding:4px 24px 4px 6px}
 .rmeta{justify-content:flex-start}
 .ract{grid-column:3;grid-row:1}.rmeta{grid-column:2/-1}
 .lanebar{display:none}
 .rh{grid-template-columns:auto minmax(0,1fr) auto}
 .rmeta:empty,.round:not(.open) .ract{display:none}
 .rhint{display:none}
 #reader{padding:10px}
 .rtab small{display:none}
}
@container workspace (min-width:731px) and (max-width:1240px){
 .cols:has(>:nth-child(4)),.lanes:has(>:nth-child(4)){grid-template-columns:repeat(2,minmax(0,1fr))!important}
}
@container workspace (min-width:731px) and (max-width:900px){
 .cols:has(>:nth-child(2)){grid-template-columns:repeat(2,minmax(0,1fr))!important}
 .cols:has(>:nth-child(3):last-child){grid-template-columns:repeat(3,minmax(0,1fr))!important}
}
@container (max-width:315px){
 .lane .lsw{font-size:16px}
 .lsw svg{width:24px;height:24px}

 .lane select.mdl,.lane select.eff{grid-column:1/-1;font-size:13px}
 .ch .mchip{order:1;flex-basis:100%;padding-left:0}
 .ch .go{margin-left:auto}
 .ch b{min-width:calc(100% - 30px)}
 .ch .sp{display:none}
}
@media(max-height:850px) and (min-width:961px){
 .top .wrap{height:58px}
 h1{height:70px;font-size:28px}
 #prompt{min-height:72px;padding:8px 12px}
 .cin{padding:6px 0}
 .lanes{margin:8px 0}
 .lane{padding:8px 12px;gap:7px}
 .feedhead{margin:14px 1px 9px}.feedhead h2{font-size:21px}
 .rh{padding:11px 14px}
}
@container workspace (max-width:730px){
 .wrap{padding-left:12px;padding-right:12px}
 h1{font-size:25px;height:66px;padding:0 3px}h1:after{right:-12px;width:55%}
 .lanes,.cols{grid-template-columns:1fr!important;gap:8px}
 .lane{padding:10px 12px}.lsw{font-size:16px}.lsw svg{width:23px;height:23px}
 .lane select.mdl,.lane select.eff{padding:5px 24px 5px 8px}
 .composer{padding:10px}
 .cin{gap:6px;flex-wrap:wrap}
 .inlineField{gap:4px;padding-left:7px;font-size:13px}
 .inlineField:has(#cwd){flex:1;min-width:75px}#cwd{width:100%;min-width:0}
 #tag,#tag:placeholder-shown:not(:focus){width:4em}
 .cin .btn.primary{padding:0 10px;height:36px;font-size:14px;gap:4px}
 .copts{padding:9px 0 0;gap:10px;font-size:13px}
 .chatopt,.judgeopt,.judgeopt label{font-size:13px;gap:6px}
 .judgeopt{border:0;padding:0;display:contents}
 .judgeopt select{max-width:100%;width:100%;min-width:0}
 .feedhead{margin:16px 2px 10px}.feedhead h2{font-size:19px}
 .rh{gap:5px;padding:12px 8px}.round.open .rq{font-size:16px}
 .rbody{padding:0 7px 10px}.hitem{flex-direction:column;align-items:stretch;gap:8px}
 .hmeta{white-space:normal;overflow-wrap:anywhere}.bar>*{max-width:100%}
 .follow{gap:5px;padding-left:8px}.follow .btn{padding:6px 8px}
 .fhint .sp{display:none}
 .brand{font-size:18px;gap:5px}.logo{width:24px;height:24px}
 #ppBtn span+span{display:none}#ppBtn{padding:0 4px}
 .langsw{gap:0;padding-left:4px}.langsw button{font-size:12px;padding:4px 5px}
 #theme,#quit{width:27px}
 nav button svg{width:16px;height:16px}
 #prompt{padding:10px;font-size:16px}
}
@container workspace (max-width:410px){
 .top .wrap{gap:3px}.langsw button{padding:4px}
 nav button{font-size:13px;gap:4px}
 .cin #attBtn{width:24px;padding:0}
 .inlineField{padding-left:5px}.inlineField svg{width:15px}
 .cin .btn.primary{padding:0 8px}
}
@container workspace (max-width:355px){
 .brand{font-size:16px}.logo{width:20px;height:20px}
 .langsw button{padding:3px;font-size:11px}
 .top .wrap{padding-left:6px;padding-right:6px}
 nav button svg,#go svg{display:none}
}

</style></head><body>
<header class="top"><div class="wrap">
  <div class="brand"><span class="logo" aria-hidden="true"><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><defs><linearGradient id="ag2" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#4C8DFF"/><stop offset=".55" stop-color="#6D6AF7"/><stop offset="1" stop-color="#A47CF2"/></linearGradient></defs><rect width="32" height="32" rx="9" fill="url(#ag2)"/><rect x="8" y="10" width="4" height="14" rx="2" fill="#fff"/><rect x="14" y="15" width="4" height="9" rx="2" fill="#fff" fill-opacity=".88"/><rect x="20" y="12.5" width="4" height="11.5" rx="2" fill="#fff" fill-opacity=".76"/><circle cx="24.6" cy="7.4" r="1.7" fill="#fff"/></svg></span><span class="word">AI Arena</span></div>
  <nav>
    <button data-v="compare" class="on" data-i18n="nav.compare">Compare</button><button data-v="history" data-i18n="nav.history">History</button>
    <button data-v="stats" data-i18n="nav.stats">Stats</button><button data-v="env" data-i18n="nav.env">Setup</button>
  </nav>
  <span class="sp"></span><span id="conn" hidden data-i18n="conn">The background service is not running. Reopen AI Arena.</span>
  <button class="btn sm ghost" id="ppBtn" aria-controls="pp" aria-expanded="false"><span class="ppico"></span><span data-i18n="pp.btn">Prompts</span></button>
  <div class="langsw" role="group" aria-label="Language"></div>
  <button class="btn sm ghost" id="quit" title="Stop the background service" data-i18n="quit" data-i18n-title="quit.title">Quit</button>
</div></header>

<main class="wrap">
<section id="v-compare">
  <div class="composer">
    <div class="cin">
      <textarea id="prompt" rows="1" placeholder="Ask a question and the selected models answer side by side" data-i18n-ph="prompt.ph"></textarea>
      <button class="ib attbtn" id="attBtn" type="button" data-i18n-title="Attach files: Word, Excel, PowerPoint, PDF, text, images and more. You can also drag files here or paste them." data-i18n-aria="att.btn"></button>
      <input type="file" id="attInput" multiple hidden>
      <button class="btn primary" id="go" data-i18n="send">Send</button>
    </div>
    <div class="atts" id="atts"></div>
    <div class="lanes" id="lanes"></div>
    <div class="copts">
      <input class="field" id="tag" placeholder="Tag, e.g. writing" list="tagList" aria-label="Tag" data-i18n-ph="tag.ph" data-i18n-aria="tag"><datalist id="tagList"></datalist>
      <input class="field" id="cwd" placeholder="Working folder (optional)" aria-label="Working folder" data-i18n-ph="cwd.ph" data-i18n-aria="cwd">
      <label class="chatopt" id="chatOpt"><input type="checkbox" id="chatMode"><span data-i18n="chat.label">Chat mode</span></label>
      <span class="judgeopt" id="judgeOpt" hidden></span>
      <span class="sp"></span><span><kbd>⌘</kbd> <kbd>Enter</kbd> <span data-i18n="toSend">to send</span></span>
    </div>
  </div>
  <div class="feedhead"><h2 data-i18n="recent">Recent comparisons</h2><span class="sp"></span><button class="btn sm ghost" id="collapseAll" data-i18n="collapseAll">Collapse all</button></div>
  <div id="feed"></div>
  <p id="empty" hidden data-i18n="empty">No comparisons yet. Ask a question above and the selected models will answer side by side.</p>
</section>

<section id="v-history" class="page" hidden>
  <div class="bar"><input class="field" id="hq" placeholder="Search questions" style="flex:1" data-i18n-ph="hq.ph" data-i18n-aria="hq.ph"><select class="field" id="htag"></select></div>
  <ul class="list" id="hlist"></ul>
</section>

<section id="v-stats" class="page" hidden>
  <div class="bar"><select class="field" id="stag"></select>
    <select class="field" id="sby"><option value="" data-i18n="sby.tool">By tool</option><option value="model" data-i18n="sby.model">By tool, model and effort</option></select>
    <span id="stotal" class="note-s" style="margin:0"></span></div>
  <table class="grid" id="stable"></table>
  <div id="sjudge"></div>
  <p class="note-s" data-i18n="stats.note">Win rate is the number of times a tool was picked as best, divided by the judged rounds it took part in. Average score counts rated answers only; average time and length count successful answers only.</p>
</section>

<section id="v-env" class="page" hidden>
  <div class="bar"><button class="btn" id="recheck" data-i18n="recheck">Check again</button><span id="envNode" class="note-s" style="margin:0"></span></div>
  <div class="bar" id="openaiPreference" hidden>
    <label class="chatopt"><input type="checkbox" role="switch" id="showOpenai"><span data-i18n="e.showOpenai">Show OpenAI GPT</span></label><span class="note-s" id="openaiKeyNote" style="margin:0" hidden data-i18n="e.openaiNoKey">Set ARENA_OPENAI_API_KEY first; until then this column stays hidden in Compare</span>
  </div>
  <div class="bar" id="judgePref" hidden>
    <label class="chatopt"><span data-i18n="e.judgeTool">Scoring model</span><select id="judgeTool" aria-label="Scoring model"></select></label>
    <span class="note-s" data-i18n="e.judgeToolNote" style="margin:0;max-width:760px"></span>
  </div>
  <div class="bar" id="desktopPref" hidden>
    <label class="chatopt"><input type="checkbox" role="switch" id="desktopSync"><span data-i18n="e.desktopSync">Add new conversations to Claude Desktop</span></label>
    <span class="note-s" id="desktopSyncNote" style="margin:0;max-width:760px"></span>
  </div>
  <div class="bar" id="codexDesktopPref" hidden>
    <label class="chatopt"><input type="checkbox" role="switch" id="codexDesktopOpen"><span data-i18n="e.codexDesktopOpen">Open new conversations in Codex App</span></label>
    <span class="note-s" data-i18n="e.codexDesktopOpenNote" style="margin:0;max-width:760px"></span>
  </div>
  <div class="bar" id="antigravityDesktopPref" hidden>
    <label class="chatopt"><input type="checkbox" role="switch" id="antigravityDesktopSync"><span data-i18n="e.antigravityDesktopSync">Sync conversations to Antigravity App</span></label>
    <span class="note-s" id="antigravityDesktopSyncNote" style="margin:0;max-width:760px"></span>
  </div>
  <table class="grid env" id="etable"></table>
  <div id="ejobs"></div>
  <details class="note-s"><summary data-i18n="env.path">Searched PATH</summary><pre id="epath" class="joblog"></pre></details>
  <p class="note-s" data-i18n="env.note">For a missing tool, click Install, then Sign in and finish the one-time sign-in in the Terminal window, then click Check again.</p>
</section>
</main>

<aside id="pp" aria-labelledby="ppTitle" inert>
  <div class="pph"><h2 id="ppTitle" data-i18n="pp.title">Prompts</h2><span class="ppn" id="ppN"></span><span class="sp"></span>
    <button class="btn sm" id="ppNew" data-i18n="pp.new">New</button><button class="ib" id="ppClose" data-i18n-title="Close" data-i18n-aria="pp.close"></button></div>
  <div class="ppbar"><input class="field" type="search" id="ppQ" data-i18n-ph="pp.search" data-i18n-aria="pp.search">
    <button class="btn sm ghost" id="ppSaveCur" data-i18n="pp.saveCur" data-i18n-title="Save what is in the question box as a prompt"></button></div>
  <div class="ppcats" id="ppCats" role="group" data-i18n-aria="pp.cats"></div>
  <div class="pplist" id="ppList"></div>
  <form class="ppform" id="ppForm" hidden>
    <label><span data-i18n="pp.f.title">Title</span><input class="field" id="ppfTitle" maxlength="200" data-i18n-ph="pp.f.titlePh"></label>
    <label><span data-i18n="pp.f.cat">Category</span><input class="field" id="ppfCat" maxlength="40" list="ppCatList" data-i18n-ph="pp.f.catPh"><datalist id="ppCatList"></datalist></label>
    <label class="grow"><span data-i18n="pp.f.body">Text</span><textarea class="field" id="ppfBody" rows="10" required></textarea></label>
    <p class="pphint" data-i18n="pp.f.hint">Write the parts you change each time as {{placeholder}}. After inserting, the first one is selected; press Tab to jump to the next.</p>
    <div class="ppfa"><button type="button" class="btn sm ghost" id="ppfCancel" data-i18n="cancel">Cancel</button><button type="submit" class="btn sm primary" data-i18n="pp.f.save">Save</button></div>
  </form>
  <p class="pphint pphelp" data-i18n="pp.help">Click a prompt to insert it into the box you used last. {{ }} marks a placeholder; press Tab to jump between them.</p>
  <div class="ppfoot"><button type="button" id="ppRestore" data-i18n="pp.restore" data-i18n-title="Add back any built-in prompts you deleted; your own prompts are not affected">Restore built-in prompts</button></div>
</aside>

<div id="reader" hidden role="dialog" aria-modal="true" aria-label="Reader" data-i18n-aria="reader">
  <div class="rp">
    <div class="rph"><div id="rtabs" style="display:flex;gap:2px;flex-wrap:wrap"></div><span class="sp"></span>
      <span class="rhint" data-i18n="reader.hint">← → switch   Esc close</span>
      <button class="ib" id="rraw" title="Raw / formatted" data-i18n-title="raw"></button><button class="ib" id="rcopy" title="Copy answer" data-i18n-title="copyAns"></button><button class="ib" id="rclose" title="Close" data-i18n-title="close"></button></div>
    <div id="rq"></div>
    <div id="rdoc" tabindex="0"></div>
  </div>
</div>
<div id="toast" hidden role="status"></div>

<script type="application/json" id="i18n-data">__I18N__</script>
<script type="application/json" id="langs-data">__LANGS__</script>
<script>
const TOKEN="__TOKEN__";
const $=(s,r=document)=>r.querySelector(s), $$=(s,r=document)=>[...r.querySelectorAll(s)];
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const ANSI=/\x1b\[[0-9;?]*[ -\/]*[@-~]/g;
const clean=t=>String(t||'').replace(ANSI,'');
const cap=s=>s?s[0].toUpperCase()+s.slice(1):'';
const tname=t=>CFG.tools[t]?.label||cap(t);
const svg=p=>`<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${p}</svg>`;
const I={chev:'<path d="M6 3.5 10.5 8 6 12.5"/>',expand:'<path d="M9.5 2.5h4v4M6.5 13.5h-4v-4M13.5 2.5 9 7M2.5 13.5 7 9"/>',
  copy:'<rect x="2.5" y="5.5" width="8" height="8" rx="1.5"/><path d="M5.5 5.5v-2a1 1 0 0 1 1-1h6a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1h-2"/>',
  code:'<path d="M5.5 4.5 2 8l3.5 3.5M10.5 4.5 14 8l-3.5 3.5"/>',close:'<path d="M4 4l8 8M12 4l-8 8"/>',
  book:'<path d="M3 2.5h7.5A2.5 2.5 0 0 1 13 5v8.5H5.5A2.5 2.5 0 0 1 3 11z"/><path d="M3 11a2.5 2.5 0 0 1 2.5-2.5H13"/>',
  star:'<path d="m8 2.3 1.75 3.55 3.9.57-2.83 2.76.67 3.9L8 11.24l-3.49 1.84.67-3.9-2.83-2.76 3.9-.57z"/>',
  pen:'<path d="m10.8 2.7 2.5 2.5-7.6 7.6H3.2v-2.5z"/>',trash:'<path d="M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.6 8.5h5.8l.6-8.5"/>',
  go:'<path d="M9.5 2.5h4v4M13.5 2.5l-6 6M12 9.5v3a1 1 0 0 1-1 1H3.5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h3"/>',
  clip:'<path d="M13.2 7.6 8.1 12.7a3.2 3.2 0 0 1-4.6-4.6l5.6-5.6a2.1 2.1 0 0 1 3 3L6.6 11a1.05 1.05 0 0 1-1.5-1.5l4.9-4.9"/>'};
/* ---------- Language ---------- */
// Interface text of every language, filled in by arena.py from locales/*.json when it serves the page.
let I18N={},LANGS=[];
try{I18N=JSON.parse($('#i18n-data').textContent);LANGS=JSON.parse($('#langs-data').textContent)}catch(e){}
if(!LANGS.length){  // an older background service is still running and did not fill in the text: offer a working Quit
  document.body.innerHTML=`<div style="max-width:620px;margin:80px auto;padding:28px 32px;border-radius:16px;background:#fff;
    box-shadow:0 18px 40px -24px rgba(30,50,110,.45);font:15px/1.7 system-ui,sans-serif;color:#1f2937">
    <h2 style="margin:0 0 8px;font-size:18px">AI Arena was updated</h2>
    <p style="margin:0 0 18px">The background service still running is an older version. Quit it, then open AI Arena again.</p>
    <button id="staleQuit" style="padding:8px 18px;border:0;border-radius:10px;background:#1E3A8A;color:#fff;font:inherit;cursor:pointer">Quit the old service</button>
    <p id="staleDone" hidden style="margin:16px 0 0;color:#047857">Stopped. Double-click AI Arena to open the new version.</p></div>`;
  document.getElementById('staleQuit').onclick=()=>fetch('/api/shutdown',{method:'POST',headers:{'Content-Type':'application/json','X-Arena-Token':TOKEN},body:'{}'})
    .catch(()=>{}).finally(()=>{document.getElementById('staleQuit').disabled=true;document.getElementById('staleDone').hidden=false});
  throw new Error('AI Arena: outdated background service');
}
const LANG_CODES=LANGS.map(l=>l.code);
let LANG=(()=>{try{const v=localStorage.getItem('arenaLang');if(LANG_CODES.includes(v))return v}catch(e){}
  for(const n of navigator.languages||[navigator.language||'']){const c=LANG_CODES.find(c=>n.toLowerCase()===c||n.toLowerCase().startsWith(c+'-'));if(c)return c}
  return LANG_CODES.includes('en')?'en':LANG_CODES[0]})();
const META=LANGS.find(l=>l.code===LANG)||{};
const TT=k=>I18N[LANG]?.[k]??I18N.en?.[k];  // raw lookup; undefined when no language has the key
const T=(k,...a)=>String(TT(k)??k).replace(/\{(\d)\}/g,(m,i)=>a[+i]??'');
const statusText=s=>TT('status.'+s)??s;
const allLangs=k=>[...new Set(LANG_CODES.map(c=>I18N[c]?.[k]).filter(Boolean))];  // a key's text in every language
const reEsc=s=>s.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
function applyI18n(){
  document.documentElement.lang=META.html_lang||LANG;
  $('.langsw').setAttribute('aria-label',T('lang.aria'));
  $$('[data-i18n]').forEach(e=>e.textContent=T(e.dataset.i18n));
  $$('[data-i18n-ph]').forEach(e=>e.placeholder=T(e.dataset.i18nPh));
  $$('[data-i18n-title]').forEach(e=>e.title=T(e.dataset.i18nTitle));
  $$('[data-i18n-aria]').forEach(e=>e.setAttribute('aria-label',T(e.dataset.i18nAria)));
  $$('.langsw button').forEach(b=>{b.classList.toggle('on',b.dataset.l===LANG);b.setAttribute('aria-pressed',b.dataset.l===LANG)});
}
$('.langsw').innerHTML=LANGS.map(l=>`<button data-l="${esc(l.code)}" lang="${esc(l.html_lang||l.code)}">${esc(l.name||l.code)}</button>`).join('');
$$('.langsw button').forEach(b=>b.onclick=()=>{if(b.dataset.l===LANG)return;try{localStorage.setItem('arenaLang',b.dataset.l)}catch(e){}location.reload()});
function md(t){t=clean(t);return (window.marked&&window.DOMPurify)?DOMPurify.sanitize(marked.parse(t)):'<pre class="rawtxt">'+esc(t)+'</pre>'}
const ls={get(k,d){try{return JSON.parse(localStorage.getItem(k))??d}catch(e){return d}},set(k,v){try{localStorage.setItem(k,JSON.stringify(v))}catch(e){}}};
function toast(m){const el=$('#toast');el.textContent=String(m);el.hidden=false;clearTimeout(toast.t);toast.t=setTimeout(()=>el.hidden=true,3500)}
function offline(on){$('#conn').hidden=on;$('#go').disabled=!on}
function api(path,opt={}){return fetch(path,{...opt,headers:{'Content-Type':'application/json','X-Arena-Token':TOKEN,'X-Arena-Lang':LANG}})
  .catch(()=>{offline(false);throw T('err.offline')})
  .then(async r=>{offline(true);const j=await r.json().catch(()=>({}));if(!r.ok)throw j.error||T('err.req',r.status);return j})}
const post=(p,b={})=>api(p,{method:'POST',body:JSON.stringify(b)});
function fmtTime(ts){const d=new Date(ts*1000),n=new Date(),loc=META.date_locale||LANG,hm=d.toLocaleTimeString(loc,{hour:'2-digit',minute:'2-digit',hour12:false});
  if(d.toDateString()===n.toDateString())return hm;
  return `${d.toLocaleDateString(loc,{month:'short',day:'numeric'})} ${hm}`}
function flash(b,t){if(b.dataset.f)return;b.dataset.f=1;const o=b.innerHTML;b.textContent=t;setTimeout(()=>{b.innerHTML=o;delete b.dataset.f},1100)}
function copyText(t,b){navigator.clipboard.writeText(t).then(()=>b&&flash(b,'✓')).catch(()=>toast(T('copyFail')))}

/* Studio is optional. Keep both views on the same state, event handlers and API. */
const studio = new URLSearchParams(location.search).get('ui') === 'studio';
const studioStrings = ({
  zh:['模型对比','切换深浅色','思考强度','评分模型'],
  ja:['モデル比較','テーマを切り替え','思考レベル','採点モデル'],
  en:['Compare models','Toggle dark mode','Effort','Scoring model']
})[LANG] || ['Compare models','Toggle dark mode','Effort','Scoring model'];
const glyph=(paths,sz=20)=>`<svg aria-hidden="true" width="${sz}" height="${sz}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">${paths}</svg>`;
function toolMark(t){
  if(!studio)return '<span class="dot"></span>';
  const repeat=(n,shape)=>Array.from({length:n},(_,i)=>`<g transform="rotate(${360*i/n} 12 12)">${shape}</g>`).join('');
  const shapes={
    claude:repeat(12,'<path d="M11.4 12.3 10.9 1.6Q12 .5 13 1.6L12.7 12.3Z" stroke="none" fill="currentColor"/>'),
    codex:repeat(6,'<path d="M6.6 12.1V6.7a5.35 5.35 0 0 1 9.97-2.7M6.6 8.9l5.4-3.12 5.4 3.12" stroke-width="1.58"/>'),
    antigravity:'<path d="M1 21 10.5 3.5Q12 .75 13.5 3.5L23 21h-5.2l-7.1-4.5 2.1-3.9 2.5 1.6L12 8 5.4 21Z" stroke="none" fill="currentColor"/>',
    gemini:'<path d="M12 1Q13 11 23 12Q13 13 12 23Q11 13 1 12Q11 11 12 1" fill="currentColor" stroke="none"/>'
  };
  const mark=Object.hasOwn(shapes,t)?shapes[t]:t==='openai'?shapes.codex:'<circle cx="12" cy="12" r="7" fill="currentColor" stroke="none"/>';
  return '<span class="toolMark">'+glyph(mark,28)+'</span>';
}
function initStudio(){
  $('#studioStyle').media='all';
  const symbols={
    compare:'<path d="M12 3v18m-5 0h10M3 6h18M5 6l-4 9h8L5 6zm14 0-4 9h8l-4-9zM1 15q4 5 8 0m6 0q4 5 8 0"/>',
    history:'<circle cx="12" cy="12" r="9.5"/><path d="M12 6v6l4 2.5"/>',
    stats:'<path d="M3 21v-7h4v7zm7 0V9h4v12zm7 0V3h4v18z"/>',
    env:'<path d="M12 1.8 21 7v10l-9 5.2L3 17V7zm0 20.4V12L3 7m9 5 9-5M7.5 4.4l9 5.2"/>',
    moon:'<path d="M21.6 14A10 10 0 0 1 10 2.4 9.75 9.75 0 1 0 21.6 14Z"/>',
    sun:'<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.4 1.4m11.2 11.2L19 19M5 19l1.4-1.4M17.6 6.4 19 5"/>',
    quit:'<path d="M12 2v10m-5.1-7.4a9 9 0 1 0 10.2 0"/>',
    tag:'<path d="M3 3h9l9.5 9.5-9 9L3 12z"/><circle cx="7.5" cy="7.5" r="1"/>',
    cwd:'<path d="M2 6q0-2 2-2h6l2.5 3H20q2 0 2 2v9q0 2-2 2H4q-2 0-2-2Z"/>',
    plane:'<path d="M22 2 2 10l8 4 4 8zM10 14 22 2"/>'
  };
  $('.logo').innerHTML=glyph('<path fill="currentColor" stroke="none" d="M1 6Q0 5.4 1 4.9L11 1q1-.4 2 0l10 3.9q1 .5 0 1L13 10q-1 .4-2 0ZM1 12q-1-.5 0-1l3.5-1.4 6.5 2.7q1 .4 2 0l6.5-2.7L23 11q1 .5 0 1L13 16.1q-1 .4-2 0Zm0 6q-1-.5 0-1l3.5-1.4 6.5 2.7q1 .4 2 0l6.5-2.7L23 17q1 .5 0 1L13 22.2q-1 .4-2 0Z"/>');
  $$('nav button').forEach(b=>b.insertAdjacentHTML('afterbegin',glyph(symbols[b.dataset.v])));
  I.book='<path d="M1.1 2.5q4-1 6.9 1.1 3-2.1 6.9-1.1v10q-4-1-6.9 1-3-2-6.9-1zm6.9 1.1v9.9"/>';
  const quit=$('#quit'),theme=document.createElement('button');
  quit.setAttribute('aria-label',T('quit.title'));quit.innerHTML=glyph(symbols.quit);
  $('#ppBtn').setAttribute('aria-label',T('pp.btn'));
  theme.id='theme';theme.className='ib';theme.title=studioStrings[1];theme.setAttribute('aria-label',theme.title);
  quit.before(theme);
  const scheme=matchMedia('(prefers-color-scheme: dark)');
  function paintTheme(dark){
    document.documentElement.classList.toggle('night',dark);
    theme.setAttribute('aria-pressed',String(dark));theme.innerHTML=glyph(dark?symbols.sun:symbols.moon);
  }
  paintTheme(ls.get('arenaStudioDark',scheme.matches));
  theme.onclick=()=>{const d=!document.documentElement.classList.contains('night');ls.set('arenaStudioDark',d);paintTheme(d)};
  $('#v-compare').insertAdjacentHTML('afterbegin','<h1>'+studioStrings[0]+'</h1>');
  $$('.page').forEach(p=>{
    const h=document.createElement('h1');h.textContent=T('nav.'+p.id.slice(2));p.prepend(h);
  });
  for(const grid of $$('.page>table, #sjudge')){
    const wrap=document.createElement('div');wrap.className='tableWrap';grid.before(wrap);wrap.append(grid);
  }
  const line=$('.cin'),promptBox=$('#prompt');
  line.before(promptBox,$('#atts'));promptBox.setAttribute('aria-label',T('prompt.ph'));
  for(const k of ['tag','cwd']){
    const field=$('#'+k),label=document.createElement('label');
    label.className='inlineField';label.innerHTML=glyph(symbols[k],18);
    field.title=field.placeholder;field.placeholder=T(k);label.append(field);$('#go').before(label);
  }
  const shortcut=$('.copts>span:last-child');
  shortcut.className='shortcut';shortcut.textContent='⌘ Enter';$('#go').before(shortcut);
  $('#go').insertAdjacentHTML('afterbegin',glyph(symbols.plane,18));
}

/* ---------- Config and model pickers ---------- */
let CFG={tools:{},order:[],tags:[]},SEL={},CUSTOM={},HEALTH={},SHOW_OPENAI=ls.get('arenaShowOpenai',false)===true;
const openaiShown=()=>SHOW_OPENAI&&CFG.tools.openai?.ready!==false;  // hidden whenever no API key is set
const visibleTools=()=>CFG.order.filter(t=>t!=='openai'||openaiShown());
const openaiSelected=()=>openaiShown()&&SEL.openai?.on===true;
const color=t=>CFG.tools[t]?.color||'#8893a3';
const effName=e=>{const l=TT('eff.'+e);return l&&l!==e?l:''};  // localized effort name, e.g. for high; English shows the code itself
const effLabel=e=>e?`${e} ${effName(e)}`.trim():'';
const dlabel=t=>CFG.tools[t]?.default_label||T('default');
function modelLabel(t,id){if(!id)return dlabel(t);const m=(CFG.tools[t]?.models||[]).find(x=>x.id===id);return m?m.label:id}
/* A model ID that already names its level (gemini-4-neon-high) fixes the effort: the picker shows that level and is disabled, and the server sends no separate effort flag. */
const modelEffort=t=>{const m=/-(minimal|low|medium|high|xhigh|max)$/.exec(SEL[t]?.model||'');return m&&(CFG.tools[t].efforts||[]).includes(m[1])?m[1]:''};
function laneHealthBadge(t){
  const h=HEALTH[t];if(!h)return '';
  const map={auth_required:['lane.authRequired','warn'],offline:['lane.offline','bad'],timeout:['lane.timeout','warn'],missing:['lane.missing','bad']};
  const m=map[h.state];if(!m)return '';
  const tip=[h.detail,T('lane.healthHint')].filter(Boolean).join('\n');
  return `<button class="lhealth ${m[1]}" type="button" data-go="env" title="${esc(tip)}">${esc(T(m[0]))}</button>`;
}
async function refreshHealth(force){try{const d=await api('/api/health'+(force?'?refresh=1':''));HEALTH=d.tools||{};renderLanes()}catch(e){}}
function renderLanes(){
  const tools=visibleTools();
  $('#lanes').style.gridTemplateColumns=tools.length?`repeat(${tools.length},minmax(0,1fr))`:'';
  $('#lanes').innerHTML=tools.map(t=>{const v=CFG.tools[t],sel=SEL[t],own=modelEffort(t);
    const opts=[{id:'',label:v.ready===false?T('lane.apiKey'):dlabel(t)},...v.models,...(CUSTOM[t]||[]).map(id=>({id,label:id}))];
    return `<div class="lane${sel.on?'':' off'}" style="--c:${esc(v.color)}" data-t="${esc(t)}">
      <button class="lsw" role="switch" aria-checked="${sel.on}" aria-disabled="${v.ready===false}" title="${esc(T(v.ready===false?'lane.apiSetup':'lane.on'))}">${studio?toolMark(t):''}<span class="box"></span>${esc(tname(t))}</button>${laneHealthBadge(t)}
      <select class="mdl${sel.model?' set':''}" aria-label="${esc(T('lane.modelAria',tname(t)))}" title="${esc(T('lane.model'))}" ${v.flag&&v.ready!==false?'':'disabled'}>
        ${opts.map(o=>`<option value="${esc(o.id)}"${o.id===sel.model?' selected':''}>${esc(o.label)}</option>`).join('')}
        ${v.flag?`<option value="__custom">${esc(T('lane.custom'))}</option>`:''}</select>
      ${(v.efforts||[]).length?`<select class="eff${own||sel.effort?' set':''}" aria-label="${esc(T('lane.effAria',tname(t)))}" title="${esc(T('lane.effTitle'))}" ${v.ready===false||own?'disabled':''}>
        <option value="">${esc(studio?studioStrings[2]+' · '+T('default'):T('lane.effDefault'))}</option>${v.efforts.map(e=>`<option value="${esc(e)}"${e===(own||sel.effort)?' selected':''} title="${esc(effName(e)||e)}">${studio?esc(studioStrings[2]+' · '+(effName(e)||e)):'Effort '+esc(e)}</option>`).join('')}</select>`:''}</div>`}).join('');
}
$('#lanes').addEventListener('click',e=>{const b=e.target.closest('.lsw');if(!b)return;const t=b.closest('.lane').dataset.t;
  if(CFG.tools[t].ready===false){toast(T('lane.apiSetup'));return}
  SEL[t].on=!SEL[t].on;ls.set('arenaSel',SEL);renderLanes()});
$('#lanes').addEventListener('change',e=>{const s=e.target.closest('select');if(!s)return;const t=s.closest('.lane').dataset.t;
  if(s.classList.contains('eff')){SEL[t].effort=s.value;ls.set('arenaSel',SEL);renderLanes();return}
  if(s.value==='__custom'){const id=(prompt(T('lane.customPrompt',tname(t)))||'').trim();
    if(id){CUSTOM[t]=[...new Set([...(CUSTOM[t]||[]),id])];ls.set('arenaCustom',CUSTOM);SEL[t].model=id}}
  else SEL[t].model=s.value;
  ls.set('arenaSel',SEL);renderLanes()});

/* ---------- Conversation threads and rounds ---------- */
// one card = one conversation thread (th); each question in it = one round (r), scored and counted separately
const ROUNDS=new Map(),TURNS=new Map(),feed=$('#feed');
const segCls=st=>!st?'':st==='run'?'run':st==='ok'?'ok':'bad';
function stateOf(s){if(!s.status)return[T('st.queued'),''];if(s.status==='run')return[T(s.waiting?'st.waiting':'st.run'),'run'];if(s.status==='ok')return[T('st.ok'),'ok'];
  if(/^exit /.test(s.status))return[T('st.err',s.status.slice(5)),'bad'];return[statusText(s.status),'bad']}
const modelText=(r,t)=>{const s=r.S[t];return s&&s.actual?s.actual:modelLabel(t,(s&&s.model)||r.models[t]||'')};
const lastTurn=th=>th.turns[th.turns.length-1];
const winText=w=>w==='tie'?T('tie'):esc(T('bestOf',tname(w)));

function makeRound(meta){
  const th={id:meta.id,meta,tools:meta.tools||[],turns:[],built:false,open:false};
  ROUNDS.set(th.id,th);
  const el=th.el=document.createElement('article');el.className='round';
  el.innerHTML=`<header class="rh" tabindex="0" aria-expanded="false">
    <span class="chev">${svg(I.chev)}</span><span class="rq"></span>
    <span class="lanebar" aria-hidden="true">${th.tools.map(t=>`<i data-t="${esc(t)}" style="--c:${esc(color(t))}"></i>`).join('')}</span>
    <span class="rmeta"><span class="nturn"></span><span class="winc"></span><span class="chatc"></span><span class="tagc"></span><time></time></span>
    <span class="ract"><button class="btn sm stop" hidden>${T('stop')}</button><button class="btn sm ghost rerun" title="${esc(T('rerun.title'))}">${studio?glyph('<path d="M21 4v6h-6M3 20v-6h6M4 9a9 9 0 0 1 16-2l1 3M3 14l1 3a9 9 0 0 0 16-2"/>',17):''}${T('rerun')}</button></span>
  </header>
  <div class="rbody" hidden><div class="turns"></div>
    <div class="atts fatts"></div>
    <div class="follow"><textarea class="fq" rows="1" placeholder="${esc(T('fq.ph'))}" aria-label="${esc(T('fq'))}"></textarea><button class="ib attbtn fatt" type="button" title="${esc(T('att.title'))}" aria-label="${esc(T('att.btn'))}"></button><input type="file" class="fattin" multiple hidden><button class="btn primary fgo">${T('fgo')}</button></div>
    <p class="fhint"><label class="fshare" title="${esc(T('peers.title'))}"><input type="checkbox" class="fpeer"${PEERS?' checked':''}> ${T('peers.label')}</label><span class="sp"></span><span>${T('fhint')} <kbd>⌘</kbd> <kbd>Enter</kbd> ${T('toSend')}</span></p></div>`;
  $('.rq',el).textContent=meta.prompt;$('time',el).textContent=fmtTime(meta.created_at);
  if(meta.tag)$('.tagc',el).innerHTML=`<span class="chip">${esc(meta.tag)}</span>`;
  if(+meta.chat)$('.chatc',el).innerHTML=`<span class="chip chat">${T('chat.chip')}</span>`;
  if((meta.attachments||[]).length)$('.tagc',el).insertAdjacentHTML('beforebegin',`<span class="chip" title="${esc(meta.attachments.map(a=>a.name).join('\n'))}">📎 ${meta.attachments.length}</span>`);
  (meta.st||'').split('|').filter(Boolean).forEach(x=>{const i=x.indexOf(':'),seg=$(`.lanebar i[data-t="${CSS.escape(x.slice(0,i))}"]`,el);if(seg)seg.className=segCls(x.slice(i+1))});
  const w=meta.last_winner??meta.winner;if(w)$('.winc',el).innerHTML=`<span class="chip win">${winText(w)}</span>`;
  if((meta.nturns||0)>1)$('.nturn',el).innerHTML=`<span class="chip">${T('rounds',meta.nturns)}</span>`;
  const rh=$('.rh',el);
  rh.onclick=e=>{if(!e.target.closest('button'))setOpen(th,!th.open)};
  rh.onkeydown=e=>{if((e.key==='Enter'||e.key===' ')&&e.target===rh){e.preventDefault();setOpen(th,!th.open)}};
  $('.rerun',el).onclick=()=>{const keep=CHAT;CHAT=!!+meta.chat;send(meta.prompt,th.tools,meta.models||{},meta.efforts||{},meta.tag||'',meta.cwd||'',[],(meta.attachments||[]).length?th.id:'').finally(()=>CHAT=keep)};
  $('.stop',el).onclick=()=>th.turns.filter(r=>r.running).forEach(r=>post('/api/cancel/'+encodeURIComponent(r.id)).catch(toast));
  const fq=$('.fq',el);
  fq.oninput=()=>{fq.style.height='auto';fq.style.height=Math.min(fq.scrollHeight,innerHeight*.3)+'px'};
  fq.onkeydown=e=>{if((e.metaKey||e.ctrlKey)&&e.key==='Enter'){e.preventDefault();follow(th)}};
  $('.fgo',el).onclick=()=>follow(th);
  $('.fpeer',el).onchange=e=>{PEERS=e.target.checked;ls.set('arenaPeers',PEERS);$$('.fpeer').forEach(x=>x.checked=PEERS)};
  th.att=makeAttacher($('.fatts',el),$('.fattin',el),$('.follow',el),$('.fatt',el));
  return th;
}
function setOpen(th,open){th.open=open;th.el.classList.toggle('open',open);$('.rbody',th.el).hidden=!open;$('.rh',th.el).setAttribute('aria-expanded',open);
  if(open&&!th.built)buildThread(th)}
async function buildThread(th){
  th.built=true;const box=$('.turns',th.el);box.innerHTML=`<p class="ph">${T('loading')}</p>`;
  try{const d=await api('/api/run/'+encodeURIComponent(th.id));box.innerHTML='';th.meta.cwd=d.cwd;
    (d.turns&&d.turns.length?d.turns:[d]).forEach((t,i)=>fillTurn(makeTurn(th,norm(t),i),t));
    foldOld(th);paintHead(th)}
  catch(e){box.innerHTML='';th.built=false;toast(e)}
}
function makeTurn(th,meta,idx){
  const r={id:meta.id,meta,th,idx,tools:meta.tools||[],models:meta.models||{},efforts:meta.efforts||{},S:{},winner:meta.winner||'',es:null,allFull:false,running:false,folded:false};
  TURNS.set(r.id,r);th.turns.push(r);
  const el=r.el=document.createElement('section');el.className='turn';
  el.innerHTML=`<div class="th2" tabindex="0" role="button" aria-expanded="true"><span class="chev sm">${svg(I.chev)}</span><span class="tn">${T('roundN',idx+1)}</span><span class="tq"></span>${+meta.peers?`<span class="chip peer" title="${esc(T('peers.title'))}">${T('peers.chip')}</span>`:''}<span class="tsum"></span></div>
    <div class="tbody">${(meta.attachments||[]).length?`<div class="tatts">${attLinks(r.id,meta.attachments)}</div>`:''}<div class="cols" style="grid-template-columns:repeat(${r.tools.length},minmax(0,1fr))"></div>
    <div class="rfoot"><button class="btn sm ghost allfull">${T('allFull')}</button>${CFG.judge?`<button class="btn sm ghost jbtn">${esc(T('j.ask',tname(CFG.judge)))}</button><span class="jres"></span>`:''}<span class="sp"></span><button class="btn sm ghost tie">${T('tie')}</button></div><details class="dis" hidden></details></div>`;
  $('.tq',el).textContent=meta.prompt;
  if(CFG.judge)$('.jbtn',el).onclick=()=>askJudge(r);
  const h2=$('.th2',el);h2.onclick=()=>fold(r,!r.folded);
  h2.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();fold(r,!r.folded)}};
  $('.tie',el).onclick=()=>setWinner(r,r.winner==='tie'?'':'tie');
  $('.allfull',el).onclick=e=>{r.allFull=!r.allFull;e.target.textContent=r.allFull?T('allFold'):T('allFull');r.tools.forEach(t=>{r.S[t].full=r.allFull;paint(r,t)})};
  $('.turns',th.el).appendChild(el);
  for(const t of r.tools){r.S[t]={out:'',log:'',status:'',secs:null,t0:null,raw:false,score:0,note:'',model:r.models[t]||'',effort:r.efforts[t]||'',actual:'',full:false};makeCol(r,t,$('.cols',el))}
  paintWinner(r);return r;
}
function fillTurn(r,d){   // finished rounds use the stored results; only running ones attach to the stream
  r.winner=d.winner||'';r.autoJudge=!!d.auto_judge;
  if(d.judgment){renderJudge(r,d.judgment);if(d.judgment.running)pollJudge(r)}
  for(const x of d.ratings||[])if(r.S[x.tool]){Object.assign(r.S[x.tool],{score:x.score,note:x.note||''});$('.note',r.S[x.tool].el).value=x.note||'';paintStars(r,x.tool)}
  paintWinner(r);
  if(d.running){openStream(r);return}
  const got=new Set();
  for(const o of d.outputs||[])if(r.S[o.tool]){got.add(o.tool);Object.assign(r.S[o.tool],{out:o.output||'',log:o.log||'',status:o.status,secs:o.seconds,
    actual:o.actual_model||'',model:o.model||r.S[o.tool].model,effort:o.effort||r.S[o.tool].effort});$('.ch b',r.S[o.tool].el).title=o.cmd||''}
  for(const t of r.tools){if(!got.has(t))r.S[t].status='interrupted';paint(r,t)}
}
function fold(r,f){r.folded=f;r.el.classList.toggle('folded',f);$('.th2',r.el).setAttribute('aria-expanded',!f)}
function foldOld(th){th.turns.forEach((r,i)=>fold(r,i<th.turns.length-1))}
function paintHead(th){
  const last=lastTurn(th),el=th.el;if(!last)return;
  el.classList.toggle('multi',th.turns.length>1);
  $('.nturn',el).innerHTML=th.turns.length>1?`<span class="chip">${T('rounds',th.turns.length)}</span>`:'';
  for(const t of th.tools){const seg=$(`.lanebar i[data-t="${CSS.escape(t)}"]`,el);if(seg)seg.className=segCls(last.S[t]?.status)}
  $('.winc',el).innerHTML=last.winner?`<span class="chip win">${winText(last.winner)}</span>`:'';
  const busy=th.turns.some(r=>r.running);
  $('.stop',el).hidden=!busy;el.classList.toggle('running',busy);$('.fgo',el).disabled=busy;
}
function makeCol(r,t,parent){
  const s=r.S[t],c=s.el=document.createElement('section');c.className='col';c.style.setProperty('--c',color(t));
  c.innerHTML=`<header class="ch">${toolMark(t)}<b>${esc(tname(t))}</b><span class="mchip"></span><span class="sp"></span>
    <span class="state"></span><span class="tm"></span>
    <button class="ib go" hidden title="${esc(T('go.title'))}" aria-label="${esc(T('go.title'))}" aria-haspopup="menu" aria-expanded="false">${svg(I.go)}</button><button class="ib raw" title="${esc(T('raw'))}" aria-pressed="false">${svg(I.code)}</button><button class="ib cp" title="${esc(T('copyAns'))}">${svg(I.copy)}</button><button class="ib ex" title="${esc(T('reader'))}">${svg(I.expand)}</button></header>
  <div class="body" tabindex="0"></div><button class="more">${T('more')}</button>
  <div class="cf"><span class="stars">${[1,2,3,4,5].map(i=>`<button class="star" data-v="${i}" aria-label="${esc(T('stars',i))}">★</button>`).join('')}</span>
    <input class="note" placeholder="${esc(T('note.ph'))}" aria-label="${esc(T('note.aria',tname(t)))}"><button class="btn sm ghost win">${T('best')}</button></div>
  <div class="jd" hidden></div>
  <details class="log"><summary>${T('log')}<span class="cost"></span></summary><pre></pre></details>`;
  $('.raw',c).onclick=()=>{s.raw=!s.raw;paint(r,t)};
  $('.cp',c).onclick=e=>copyText(clean(s.out),e.currentTarget);
  $('.ex',c).onclick=()=>openReader(r,t);
  $('.go',c).onclick=e=>goMenu(r,t,e.currentTarget);
  $('.more',c).onclick=()=>{s.full=!s.full;paint(r,t);if(!s.full)c.scrollIntoView({block:'nearest'})};
  $$('.star',c).forEach(b=>b.onclick=()=>rate(r,t,s.score===+b.dataset.v?0:+b.dataset.v));
  $('.note',c).onchange=e=>{s.note=e.target.value;rate(r,t,s.score)};
  $('.win',c).onclick=()=>setWinner(r,r.winner===t?'':t);
  parent.appendChild(c);paint(r,t);
}
function content(s,t){
  if(s.out)return s.raw?`<pre class="rawtxt">${esc(clean(s.out))}</pre>`:`<div class="md">${md(s.out)}</div>`;
  if(s.status==='not_installed')return `<p class="ph">${T('c.notFound')}<a href="#" data-go="env">${T('c.install')}</a></p>`;
  if(s.status==='auth_required')return `<p class="ph">${T('c.authRequired')}${t?`<button class="btn sm primary" type="button" data-login="${esc(t)}">${T('c.signInNow')}</button>`:''}<a href="#" data-go="env">${T('c.openSetup')}</a></p>`;
  if(s.status==='offline')return `<p class="ph">${T('c.offline')} <a href="#" data-go="env">${T('c.openSetup')}</a></p>`;
  if(s.status==='idle_timeout')return `<p class="ph">${T('c.idleTimeout')} <a href="#" data-go="env">${T('c.openSetup')}</a></p>`;
  if(s.status==='run')return `<p class="ph thinking">${T(s.waiting?'st.waiting':'c.thinking')}</p>`;
  if(s.status)return `<p class="ph">${T('c.noOut')}</p>`;
  return `<p class="ph">${T('st.queued')}</p>`;
}
function decorate(root){$$('.md pre',root).forEach(p=>{const txt=(p.querySelector('code')||p).textContent,b=document.createElement('button');
  b.className='pcopy';b.textContent=T('copy');b.onclick=e=>{e.stopPropagation();navigator.clipboard.writeText(txt);b.textContent=T('copied');setTimeout(()=>b.textContent=T('copy'),1100)};p.appendChild(b)})}
const dirty=new Map();let raf=0;
function paint(r,t){dirty.set(r.id+'|'+t,[r,t]);if(!raf)raf=requestAnimationFrame(()=>{raf=0;for(const [a,b] of dirty.values())render(a,b);dirty.clear()})}
function render(r,t){
  const s=r.S[t],c=s&&s.el;if(!c)return;
  const body=$('.body',c),atBottom=body.scrollHeight-body.scrollTop-body.clientHeight<60;
  body.innerHTML=content(s,t);decorate(body);
  c.classList.toggle('full',s.full);
  if(s.status==='run'&&atBottom&&!s.full)body.scrollTop=body.scrollHeight;
  c.classList.toggle('overflow',s.full||body.scrollHeight>body.clientHeight+8);
  $('.more',c).textContent=s.full?T('less'):T('more');
  $('.log pre',c).textContent=clean(s.log)||T('logEmpty');
  $('.go',c).hidden=!(s.status==='ok'&&canContinue(t));
  const [lab,cls]=stateOf(s),st=$('.state',c);st.textContent=lab;st.className='state '+cls;
  const mc=$('.mchip',c);mc.textContent=modelText(r,t)+(s.effort?' / '+s.effort:'');
  mc.title=(s.actual?T('m.actual',s.actual)+(s.model?T('m.chosen',modelLabel(t,s.model)):''):T('m.model',modelLabel(t,s.model)))
    +(s.effort?'\n'+T('m.effort',effLabel(s.effort)):'');
  const cost=(s.log.match(/cost=\$([\d.]+)/)||[])[1];$('.cost',c).textContent=cost?T('cost',(+cost).toFixed(3)):'';
  $('.raw',c).setAttribute('aria-pressed',s.raw);
  if(r===lastTurn(r.th))paintHead(r.th);
  if(READER.r===r&&READER.t===t)renderReader(false);
}
setInterval(()=>{for(const r of TURNS.values())for(const t of r.tools){const s=r.S[t],el=s&&s.el&&$('.tm',s.el);if(!el)continue;
  el.textContent=s.secs!=null?s.secs+'s':s.t0?((Date.now()-s.t0)/1000).toFixed(1)+'s':''}},200);
function setRunning(r,on){r.running=on;paintHead(r.th)}
function openStream(r){
  if(r.es)r.es.close();
  const es=r.es=new EventSource(`/api/stream/${encodeURIComponent(r.id)}?token=${TOKEN}`);
  es.onopen=()=>{for(const t of r.tools){Object.assign(r.S[t],{out:'',log:'',status:'',secs:null,t0:null,actual:''});paint(r,t)}};
  es.onmessage=e=>{const ev=JSON.parse(e.data);
    if(ev.type==='end'){es.close();r.es=null;setRunning(r,false);refreshTags();if(r.autoJudge)pollJudge(r,true);return}
    const s=r.S[ev.tool];if(!s)return;
    s.waiting=ev.waiting===true;
    if(ev.type==='start'){s.status='run';s.t0=Date.now();if(ev.model!=null)s.model=ev.model;if(ev.effort!=null)s.effort=ev.effort;setRunning(r,true);$('.ch b',s.el).title=ev.cmd||''}
    else if(ev.type==='out')s.out+=ev.data;else if(ev.type==='log')s.log+=ev.data;
    else if(ev.type==='meta')s.actual=ev.model;else if(ev.type==='done'){s.status=ev.status;s.secs=ev.seconds;
      const hm={ok:'ready',auth_required:'auth_required',offline:'offline',idle_timeout:'timeout',not_installed:'missing'};
      if(hm[ev.status]){HEALTH[ev.tool]={state:hm[ev.status],detail:ev.status==='ok'?(HEALTH[ev.tool]?.state==='ready'?HEALTH[ev.tool].detail:''):''};renderLanes()}}
    paint(r,ev.tool)};
}
function paintStars(r,t){$$('.star',r.S[t].el).forEach(b=>b.classList.toggle('on',+b.dataset.v<=r.S[t].score))}
function rate(r,t,v){r.S[t].score=v;paintStars(r,t);post('/api/rate',{run_id:r.id,tool:t,score:v,note:r.S[t].note}).catch(toast)}
function paintWinner(r){const w=r.winner;
  for(const t in r.S){const c=r.S[t].el;if(c){c.classList.toggle('won',w===t);$('.win',c).classList.toggle('on',w===t)}}
  $('.tie',r.el).classList.toggle('on',w==='tie');
  $('.tsum',r.el).innerHTML=w?`<span class="chip win">${winText(w)}</span>`:'';
  if(r===lastTurn(r.th))paintHead(r.th)}
function setWinner(r,w){r.winner=w;r.meta.winner=w;paintWinner(r);if(r.judge)renderJudge(r,r.judge);post('/api/winner',{run_id:r.id,winner:w}).catch(toast)}

/* ---------- Continue a session in the tool's own app or in Terminal ---------- */
const canContinue=t=>!!(CFG.tools[t]?.continue_app||CFG.tools[t]?.continue_terminal);
function goClose(){const m=$('#gomenu');if(!m)return;m.remove();$$('.ib.go[aria-expanded="true"]').forEach(b=>b.setAttribute('aria-expanded','false'))}
function goMenu(r,t,btn){
  const open=btn.getAttribute('aria-expanded')==='true';goClose();if(open)return;
  const v=CFG.tools[t]||{},m=document.createElement('div');m.id='gomenu';m.setAttribute('role','menu');
  m.innerHTML=(v.continue_app?`<button role="menuitem" data-a="app">${esc(T('go.app',v.continue_app))}</button>`:'')
    +(v.continue_terminal?`<button role="menuitem" data-a="terminal">${esc(T('go.terminal'))}</button><button role="menuitem" data-a="command">${esc(T('go.copy'))}</button>`:'')
    +`<p>${esc(T('go.note'))}</p>`;
  document.body.appendChild(m);btn.setAttribute('aria-expanded','true');
  const b=btn.getBoundingClientRect(),w=m.offsetWidth;
  m.style.top=(b.bottom+6)+'px';m.style.left=Math.max(8,Math.min(innerWidth-w-8,b.right-w))+'px';
  m.querySelector('button')?.focus();
  m.onclick=async e=>{const it=e.target.closest('button');if(!it)return;goClose();
    try{const d=await post('/api/continue',{run:r.id,tool:t,action:it.dataset.a});
      if(it.dataset.a==='command'){await navigator.clipboard.writeText(d.command).catch(()=>{});return toast(T('go.copied')+'\n'+d.command)}
      toast(d.message+(it.dataset.a==='app'&&v.continue_via_url?' '+T('go.urlHint'):''))}catch(err){toast(err)}};
  m.onkeydown=e=>{if(e.key==='Escape'){goClose();btn.focus()}};
}
document.addEventListener('mousedown',e=>{if($('#gomenu')&&!e.target.closest('#gomenu,.ib.go'))goClose()});
addEventListener('scroll',goClose,true);

/* ---------- Prompt library (right-side panel) ---------- */
const PP={items:[],cat:'',q:'',edit:null,target:null,loaded:false};
const PH_RE=/\{\{[^{}\n]*\}\}/g;
const ppDocked=()=>matchMedia('(min-width:1200px)').matches;
function ppOpen(on){
  document.body.classList.toggle('ppo',on);$('#pp').inert=!on;$('#ppBtn').setAttribute('aria-expanded',on);ls.set('arenaPP',on);
  if(on){if(!PP.loaded)ppLoad();setTimeout(()=>$('#ppQ').focus(),60)}
}
async function ppLoad(){try{PP.items=await api('/api/prompts');PP.loaded=true;ppRender()}catch(e){toast(e)}}
function ppRender(){
  $('#ppN').textContent=PP.items.length?String(PP.items.length):'';
  const cats=[...new Set([...PP.items].sort((a,b)=>b.created_at-a.created_at).map(x=>x.category).filter(Boolean))];  // your categories first, then built-in categories in catalog order
  if(PP.cat&&!cats.includes(PP.cat))PP.cat='';
  $('#ppCats').innerHTML=cats.length?[['',T('pp.all')],...cats.map(c=>[c,c])].map(([v,l])=>`<button type="button" data-c="${esc(v)}" aria-pressed="${PP.cat===v}">${esc(l)}</button>`).join(''):'';
  $('#ppCatList').innerHTML=cats.map(c=>`<option value="${esc(c)}">`).join('');
  const qq=PP.q.trim().toLowerCase();
  const list=PP.items.filter(x=>(!PP.cat||x.category===PP.cat)&&(!qq||(x.title+'\n'+x.body+'\n'+x.category).toLowerCase().includes(qq)));
  const hl=s=>esc(s).replace(/\{\{[^{}\n]*\}\}/g,m=>`<mark>${m}</mark>`);
  $('#ppList').innerHTML=list.length?list.map(x=>`<div class="pi" data-id="${esc(x.id)}">
    <button type="button" class="pib" title="${esc(T('pp.insert'))}"><span class="pit">${x.pinned?`<span class="pin" aria-label="${esc(T('pp.pinned'))}">${svg(I.star)}</span>`:''}<span>${esc(x.title)}</span>${x.category?`<span class="pic">${esc(x.category)}</span>`:''}</span>
    <span class="pip">${hl(x.body)}</span></button>
    <div class="pia"><button type="button" class="ib pinb${x.pinned?' on':''}" aria-pressed="${!!x.pinned}" title="${esc(T(x.pinned?'pp.unpin':'pp.pin'))}" aria-label="${esc(T(x.pinned?'pp.unpin':'pp.pin'))}">${svg(I.star)}</button><button type="button" class="ib edb" title="${esc(T('pp.edit'))}" aria-label="${esc(T('pp.edit'))}">${svg(I.pen)}</button><button type="button" class="ib delb" title="${esc(T('pp.del'))}" aria-label="${esc(T('pp.del'))}">${svg(I.trash)}</button></div></div>`).join('')
    :`<p class="ppempty">${esc(T(PP.items.length?'pp.noMatch':'pp.empty'))}</p>`;
}
function ppForm(item,body){
  PP.edit=item||{};$('#ppForm').hidden=false;$('#ppList').hidden=$('.ppbar').hidden=$('#ppCats').hidden=$('.pphelp').hidden=$('.ppfoot').hidden=true;
  $('#ppfTitle').value=item?.title||'';$('#ppfCat').value=item?.category||PP.cat||'';$('#ppfBody').value=body??item?.body??'';
  ($('#ppfBody').value?$('#ppfTitle'):$('#ppfBody')).focus();
}
function ppFormClose(){PP.edit=null;$('#ppForm').hidden=true;$('#ppList').hidden=$('.ppbar').hidden=$('#ppCats').hidden=$('.pphelp').hidden=$('.ppfoot').hidden=false}
function ppTarget(){const t=PP.target;return t&&t.isConnected&&t.offsetParent?t:$('#prompt')}
function selectPlaceholder(ta,from){
  PH_RE.lastIndex=0;const all=[...ta.value.matchAll(PH_RE)];if(!all.length)return false;
  const m=all.find(x=>x.index>=from)||all[0];ta.focus();ta.setSelectionRange(m.index,m.index+m[0].length);return true;
}
function ppInsert(x){
  if(!$('#v-compare').offsetParent)show('compare');
  const ta=ppTarget(),s=ta.selectionStart??ta.value.length,e=ta.selectionEnd??s;
  const pre=ta.value.slice(0,s),sep=pre&&!/\n\s*$/.test(pre)?'\n\n':'';
  ta.focus();ta.setRangeText(sep+x.body,s,e,'end');ta.dispatchEvent(new Event('input',{bubbles:true}));
  if(!selectPlaceholder(ta,s))ta.setSelectionRange(ta.selectionEnd,ta.selectionEnd);
  post('/api/prompts/use/'+encodeURIComponent(x.id)).catch(()=>{});
  if(!ppDocked())ppOpen(false);
}
document.addEventListener('focusin',e=>{if(e.target.matches('#prompt,.fq'))PP.target=e.target});
document.addEventListener('keydown',e=>{  // Tab jumps to the next {{placeholder}}
  const ta=e.target;if(e.key!=='Tab'||e.shiftKey||e.altKey||e.metaKey||e.ctrlKey||!ta.matches?.('#prompt,.fq'))return;
  PH_RE.lastIndex=0;if(!PH_RE.test(ta.value))return;
  e.preventDefault();selectPlaceholder(ta,ta.selectionEnd);
});
function ppInit(){
  $('#ppBtn .ppico').innerHTML=svg(I.book);$('#ppClose').innerHTML=svg(I.close);
  $('#ppBtn').onclick=()=>ppOpen(!document.body.classList.contains('ppo'));
  $('#ppClose').onclick=()=>{ppOpen(false);$('#ppBtn').focus()};
  $('#pp').addEventListener('keydown',e=>{if(e.key==='Escape'){e.stopPropagation();if(!$('#ppForm').hidden)ppFormClose();else{ppOpen(false);$('#ppBtn').focus()}}});
  $('#ppQ').oninput=e=>{PP.q=e.target.value;ppRender()};
  $('#ppQ').onkeydown=e=>{if(e.key==='Enter'){const b=$('#ppList .pib');if(b){e.preventDefault();b.click()}}};
  $('#ppCats').onclick=e=>{const b=e.target.closest('button');if(!b)return;PP.cat=b.dataset.c;ppRender()};
  $('#ppNew').onclick=()=>ppForm(null);
  $('#ppSaveCur').onclick=()=>{const v=ppTarget().value.trim();if(!v)return toast(T('pp.nothing'));ppForm(null,v)};
  $('#ppfCancel').onclick=ppFormClose;
  $('#ppRestore').onclick=async()=>{try{const r=await post('/api/prompts/restore');await ppLoad();toast(r.restored?T('pp.restored',r.restored):T('pp.restoredNone'))}catch(e){toast(e)}};
  $('#ppForm').onsubmit=async e=>{e.preventDefault();
    const body=$('#ppfBody').value.trim();if(!body)return $('#ppfBody').focus();
    try{const it=await post('/api/prompts',{id:PP.edit?.id||'',title:$('#ppfTitle').value,category:$('#ppfCat').value,body,pinned:PP.edit?.pinned||0});
      const i=PP.items.findIndex(x=>x.id===it.id);if(i>=0)PP.items[i]=it;else PP.items.unshift(it);
      ppFormClose();ppRender();toast(T('pp.saved'))}catch(err){toast(err)}};
  $('#ppList').onclick=async e=>{
    const row=e.target.closest('.pi');if(!row)return;const x=PP.items.find(i=>i.id===row.dataset.id);if(!x)return;
    if(e.target.closest('.pinb')){x.pinned=x.pinned?0:1;await post('/api/prompts/pin/'+encodeURIComponent(x.id),{pinned:x.pinned}).catch(toast);
      PP.items.sort((a,b)=>(b.pinned-a.pinned)||(b.created_at-a.created_at));return ppRender()}
    if(e.target.closest('.edb'))return ppForm(x);
    const d=e.target.closest('.delb');
    if(d){if(d.dataset.sure){await post('/api/prompts/delete/'+encodeURIComponent(x.id)).catch(toast);PP.items=PP.items.filter(i=>i!==x);return ppRender()}
      d.dataset.sure='1';d.classList.add('danger');d.textContent=T('pp.sure');setTimeout(()=>{if(d.isConnected){delete d.dataset.sure;d.classList.remove('danger');d.innerHTML=svg(I.trash)}},3000);return}
    if(e.target.closest('.pib'))ppInsert(x);
  };
  if(ls.get('arenaPP',false))ppOpen(true);
}

/* ---------- Dynamic model lists (agy models is read in the background and synced to the picker when ready) ---------- */
let modelsT=0;
function modelsLater(n=0){
  clearTimeout(modelsT);
  const hasDyn=CFG.order.some(t=>CFG.tools[t].dynamic);
  const needEmpty=CFG.order.some(t=>CFG.tools[t].dynamic&&!(CFG.tools[t].models||[]).length);
  if(!hasDyn||n>=20||(!CFG.models_refreshing&&!needEmpty))return;
  modelsT=setTimeout(async()=>{try{const c=await api('/api/config');CFG.models_refreshing=!!c.models_refreshing;let got=false;
    for(const t of CFG.order){if(!CFG.tools[t].dynamic)continue;const next=c.tools[t]?.models||[];
      if(next.length&&JSON.stringify(CFG.tools[t].models||[])!==JSON.stringify(next)){CFG.tools[t].models=next;got=true}}
    if(got)renderLanes()}catch(e){}modelsLater(n+1)},n<4?2500:5000);
}

/* ---------- Attachments ---------- */
const fmtSize=n=>n<1024?n+' B':n<1048576?(n/1024).toFixed(0)+' KB':(n/1048576).toFixed(1)+' MB';
const kindTag=a=>({Word:'DOC',Excel:'XLS',PowerPoint:'PPT',PDF:'PDF',RTF:'RTF',ODT:'ODT',CSV:'CSV',image:'IMG',text:'TXT'}[a.kind]||(a.ext||'').replace('.','').slice(0,4).toUpperCase()||'FILE');
const attStatus=a=>a.chars>0?T('att.chars',a.chars.toLocaleString()):a.kind==='image'?T('att.image'):T('att.noText');
function makeAttacher(box,input,dropZone,btn){
  const A={items:[]};
  const render=()=>{box.innerHTML=A.items.map((a,i)=>`<span class="att${a.state==='up'?' up':a.state==='err'?' err':''}" title="${esc(a.name+'  '+fmtSize(a.size||0))}">
    <span class="ak">${esc(kindTag(a))}</span><span class="an">${esc(a.name)}</span>
    <span class="as">${a.state==='up'?T('att.uploading'):a.state==='err'?esc(a.err||T('att.fail')):esc(attStatus(a))}</span>
    <button class="ax" type="button" data-i="${i}" aria-label="${esc(T('att.remove'))} ${esc(a.name)}">×</button></span>`).join('')};
  box.addEventListener('click',e=>{const b=e.target.closest('.ax');if(!b)return;A.items.splice(+b.dataset.i,1);render()});
  A.add=files=>{for(const f of files){
    if(f.size>50*1048576){toast(T('att.tooBig',f.name));continue}
    const it={name:f.name,size:f.size,state:'up',ext:(f.name.match(/\.[^.]+$/)||[''])[0].toLowerCase()};A.items.push(it);render();
    fetch('/api/upload',{method:'POST',headers:{'X-Arena-Token':TOKEN,'X-Arena-Lang':LANG,'X-File-Name':encodeURIComponent(f.name),'Content-Type':'application/octet-stream'},body:f})
      .then(async r=>{const j=await r.json().catch(()=>({}));if(!r.ok)throw j.error||T('att.fail');Object.assign(it,j,{state:'ok'})})
      .catch(e=>{it.state='err';it.err=String(e)}).finally(render)}};
  A.ids=()=>A.items.filter(a=>a.state==='ok').map(a=>a.id);
  A.pending=()=>A.items.some(a=>a.state==='up');
  A.clear=()=>{A.items=[];render()};
  btn.innerHTML=svg(I.clip);btn.onclick=()=>input.click();
  input.onchange=()=>{A.add([...input.files]);input.value=''};
  dropZone.addEventListener('dragover',e=>{if([...e.dataTransfer.types].includes('Files')){e.preventDefault();dropZone.classList.add('drop')}});
  dropZone.addEventListener('dragleave',e=>{if(!dropZone.contains(e.relatedTarget))dropZone.classList.remove('drop')});
  dropZone.addEventListener('drop',e=>{if(!e.dataTransfer.files.length)return;e.preventDefault();dropZone.classList.remove('drop');A.add([...e.dataTransfer.files])});
  dropZone.addEventListener('paste',e=>{const fs=[...(e.clipboardData?.files||[])];if(fs.length){e.preventDefault();A.add(fs)}});
  return A;
}
const fileUrl=(rid,a)=>`/api/file/${encodeURIComponent(rid)}/${encodeURIComponent(a.id)}/${encodeURIComponent(a.name)}?token=${TOKEN}`;
function attLinks(rid,list){return (list||[]).map(a=>`<a class="att" href="${fileUrl(rid,a)}" target="_blank" rel="noopener" title="${esc(T('att.open'))}"><span class="ak">${esc(kindTag(a))}</span><span class="an">${esc(a.name)}</span><span class="as">${esc(attStatus(a))}</span></a>`).join('')}
let COMPOSER_ATT=null;

/* ---------- Scoring (anonymous review by a third-party model) ---------- */
let JSEL={model:'',auto:false},CHAT=true,PEERS=(()=>{try{return localStorage.getItem('arenaPeers')!=='false'}catch(e){return true}})();
function renderJudgeOpt(){
  const box=$('#judgeOpt');if(!CFG.judge){box.hidden=true;return}
  const v=CFG.tools[CFG.judge],opts=[{id:'',label:dlabel(CFG.judge)},...(v.models||[])];
  box.hidden=false;
  box.innerHTML=`<label title="${esc(T('j.autoTitle',tname(CFG.judge)))}"><input type="checkbox" id="jauto" ${JSEL.auto?'checked':''}>${esc(T('j.auto',tname(CFG.judge)))}</label>
    <select id="jmodel" aria-label="${esc(T('j.modelAria'))}">${opts.map(o=>`<option value="${esc(o.id)}"${o.id===JSEL.model?' selected':''}>${esc(studio?studioStrings[3]+' · '+o.label:o.label)}</option>`).join('')}</select>`;
  $('#jauto').onchange=e=>{JSEL.auto=e.target.checked;ls.set('arenaJudge',JSEL)};
  $('#jmodel').onchange=e=>{JSEL.model=e.target.value;ls.set('arenaJudge',JSEL)};
}
async function askJudge(r){
  const b=$('.jbtn',r.el);b.disabled=true;
  try{await post('/api/judge/'+encodeURIComponent(r.id),{model:JSEL.model});renderJudge(r,{status:'running',running:true});pollJudge(r)}
  catch(e){b.disabled=false;toast(e)}
}
function pollJudge(r,waitStart){
  clearTimeout(r.jt);let tries=0;
  const tick=async()=>{tries++;
    try{const j=await api('/api/judge/'+encodeURIComponent(r.id));renderJudge(r,j);if(j.running||j.status==='running')r.jt=setTimeout(tick,2000)}
    catch(e){if(waitStart&&tries<8)r.jt=setTimeout(tick,1500)}};
  r.jt=setTimeout(tick,waitStart?1200:2000);
}
function deanon(t,map){  // map the anonymous labels in Grok's comments (Answer A, A vs C) back to tool names
  const nm=l=>map&&map[l]?tname(map[l]):null;
  return String(t||'').replace(new RegExp(`(?:${[...allLangs('j.answerWord'),'Answer','Response'].map(reEsc).join('|')})\\s*([A-H])\\b`,'g'),(m,l)=>nm(l)||m).replace(/\b([A-H])'s\b/g,(m,l)=>nm(l)?nm(l)+"'s":m)
    .replace(/(^|[^A-Za-z0-9])([A-H])(?=\s*(?:[\u4e00-\u9fff，。、：；！？,.;:!?）)]|$))/g,(m,p,l)=>nm(l)?p+nm(l):m);
}
function renderJudge(r,j){
  r.judge=j;const name=esc(tname(j.judge||CFG.judge||'grok')),b=$('.jbtn',r.el),res=$('.jres',r.el);if(!res)return;
  const busy=j.running||j.status==='running';
  b.disabled=busy;b.textContent=busy?T('j.busy',tname(j.judge||CFG.judge)):j.status==='ok'?T('j.again'):j.status?T('j.retry'):T('j.ask',tname(CFG.judge));
  res.classList.toggle('err',j.status==='error');res.title='';
  for(const t of r.tools){const jd=$('.jd',r.S[t].el);jd.hidden=true;jd.innerHTML=''}
  {const d=$('.dis',r.el);if(d&&j.status!=='ok'){d.hidden=true;d.innerHTML=''}}
  if(busy){const tail=clean(j.raw||'').trim().split('\n').filter(Boolean).pop()||'';
    res.textContent=T('j.sending',tname(j.judge||CFG.judge||'grok'))+(j.elapsed!=null?'  '+T('j.elapsed',Math.round(j.elapsed)):'');
    res.title=tail?T('j.last',tail.slice(-300)):'';return}
  if(j.status==='error'){res.textContent=T('j.fail',j.reason||T('j.unknown'));res.title=(j.raw||'').slice(-2000);return}
  if(j.status!=='ok'){res.textContent='';return}
  for(const x of j.scores||[]){const s=r.S[x.tool];if(!s)continue;const jd=$('.jd',s.el);jd.hidden=false;
    const det=Object.entries(x.detail||{}).map(([k,v])=>(T('k.'+k)||k)+' '+v).join('  ');
    jd.innerHTML=`<b>${name} ${x.overall!=null?x.overall:'—'}/5</b>${esc(deanon(x.comment,j.mapping))}${det?`<span class="jx">${esc(det)}</span>`:''}`}
  const best=j.best==='tie'?T('tie'):j.best?tname(j.best):T('j.none');
  const agree=r.winner&&j.best?(r.winner===j.best?`<span class="agree">${T('j.agree')}</span>`:''):'';
  renderConflicts(r,j);
  const why=deanon(j.reason,j.mapping);res.innerHTML=`${esc(T('j.best',tname(j.judge||CFG.judge||'grok')))}<b>${esc(best)}</b>${agree}${why?esc(T('j.sep'))+esc(why):''}`;res.title=why;
}

function renderConflicts(r,j){  // consensus and conflicts: each tool's position sits under that tool's answer column
  const box=$('.dis',r.el);if(!box)return;
  const res=j.result||{},cons=res.consensus_n||[],conf=res.conflicts_n||[];
  if(!cons.length&&!conf.length){box.hidden=true;box.innerHTML='';return}
  const nf=conf.filter(c=>c.kind==='fact').length,wasOpen=box.dataset.done?box.open:null;
  const sub=[conf.length?T(conf.length===1?'d.nConf1':'d.nConf',conf.length)+(nf?T('d.nFact',nf):''):T('d.noConf'),cons.length?T(cons.length===1?'d.nCons1':'d.nCons',cons.length):''].filter(Boolean).join(T('d.dot'));
  const D=x=>esc(deanon(x,j.mapping));
  box.innerHTML=`<summary><span class="chev sm">${svg(I.chev)}</span>${esc(T('d.title'))}<span class="dsub">${esc(sub)}</span></summary>
  <div class="dbody">${conf.map(c=>`<div class="dc"><div class="dt"><span class="dk ${esc(c.kind)}">${esc(T('d.k.'+c.kind))}</span><span>${D(c.topic)}</span></div>
    <div class="dp" style="grid-template-columns:repeat(${r.tools.length},minmax(0,1fr))">${r.tools.map(t=>{const v=(c.positions||{})[t];
      const nm=!v||new RegExp(`^(${[...allLangs('d.na'),'not mentioned'].map(reEsc).join('|')})[.。]?$`,'i').test(v.trim());
      return `<div class="${nm?'nm':''}" style="--c:${esc(color(t))}"><b>${esc(tname(t))}</b>${v?D(v):esc(T('d.na'))}</div>`}).join('')}</div>
    ${c.verdict?`<div class="dv"><b>${esc(T('d.verdict',tname(CFG.judge||'grok')))}</b>${D(c.verdict)}</div>`:''}</div>`).join('')}
  ${cons.length?`<ul class="dcons"><b>${esc(T('d.cons'))}</b>${cons.map(x=>`<li>${D(x)}</li>`).join('')}</ul>`:''}</div>`;
  box.hidden=false;box.open=wasOpen!=null?wasOpen:conf.length>0;box.dataset.done='1';
}

async function send(prompt,tools,models,efforts,tag,cwd,atts,copyFrom){
  tools=tools.filter(t=>t!=='openai'||openaiSelected());
  if(!tools.length){toast(T('t.enableOpenai'));return false}
  try{const d=await post('/api/run',{prompt,tools,models,efforts,tag,cwd,judge:!!(CFG.judge&&JSEL.auto),judge_model:JSEL.model,chat:CHAT,attachments:(atts||[]).map(a=>a.id),copy_attachments_from:copyFrom||''});
    for(const x of ROUNDS.values())if(x.open)setOpen(x,false);
    const meta={id:d.id,prompt,tag:d.tag,created_at:Date.now()/1000,tools:d.tools,models:d.models||{},efforts:d.efforts||{},winner:'',cwd,chat:d.chat?1:0,
      attachments:d.attachments||(atts||[]).map(({id,name,size,kind,ext,chars})=>({id,name,size,kind,ext,chars}))};
    const th=makeRound(meta);th.built=true;
    $('#empty').hidden=true;feed.prepend(th.el);
    const r=makeTurn(th,meta,0);r.autoJudge=!!(CFG.judge&&JSEL.auto);setOpen(th,true);paintHead(th);openStream(r);
    window.scrollTo({top:0,behavior:'smooth'});return true}
  catch(e){toast(e);return false}
}
async function follow(th){
  const fq=$('.fq',th.el),p=fq.value.trim(),last=lastTurn(th);if(!p)return fq.focus();if(!last)return;
  if(th.turns.some(r=>r.running))return toast(T('t.busy'));
  if(th.att.pending())return toast(T('att.pending'));
  const atts=th.att.items.filter(a=>a.state==='ok');
  try{const d=await post('/api/run',{prompt:p,parent:last.id,judge:!!(CFG.judge&&JSEL.auto),judge_model:JSEL.model,attachments:atts.map(a=>a.id),share_peers:PEERS,include_openai:openaiSelected()});
    const r=makeTurn(th,{id:d.id,prompt:p,tools:d.tools,models:d.models||{},efforts:d.efforts||{},winner:'',peers:d.peers||0,
      attachments:atts.map(({id,name,size,kind,ext,chars})=>({id,name,size,kind,ext,chars}))},th.turns.length);
    th.att.clear();
    r.autoJudge=!!(CFG.judge&&JSEL.auto);
    foldOld(th);paintHead(th);openStream(r);fq.value='';fq.style.height='auto';
    r.el.scrollIntoView({behavior:'smooth',block:'start'})}
  catch(e){toast(e)}
}
function submitComposer(){
  const p=$('#prompt').value.trim();if(!p)return $('#prompt').focus();
  const tools=visibleTools().filter(t=>SEL[t].on);if(!tools.length)return toast(T('t.pickTool'));
  if(COMPOSER_ATT.pending())return toast(T('att.pending'));
  const atts=COMPOSER_ATT.items.filter(a=>a.state==='ok');
  send(p,tools,Object.fromEntries(tools.map(t=>[t,SEL[t].model||''])),Object.fromEntries(tools.map(t=>[t,SEL[t].effort||''])),
    $('#tag').value.trim(),$('#cwd').value.trim(),atts)
    .then(ok=>{if(ok){$('#prompt').value='';autosize();COMPOSER_ATT.clear()}});
}
function autosize(){const p=$('#prompt');p.style.height='auto';p.style.height=Math.min(p.scrollHeight,innerHeight*.4)+'px'}
$('#prompt').addEventListener('input',autosize);
$('#prompt').addEventListener('keydown',e=>{if((e.metaKey||e.ctrlKey)&&e.key==='Enter'){e.preventDefault();submitComposer()}});
$('#go').onclick=submitComposer;
$('#collapseAll').onclick=()=>{for(const th of ROUNDS.values())if(th.open)setOpen(th,false)};
const pj=(v,d)=>typeof v==='string'?(()=>{try{return JSON.parse(v||'null')??d}catch(e){return d}})():(v||d);
const norm=m=>({...m,tools:pj(m.tools,[]),models:pj(m.models,{}),efforts:pj(m.efforts,{}),attachments:pj(m.attachments,[])});
async function loadFeed(){
  const d=await api('/api/history?limit=20');feed.innerHTML='';ROUNDS.clear();TURNS.clear();
  for(const m of d.runs)feed.appendChild(makeRound(norm(m)).el);
  $('#empty').hidden=d.runs.length>0;
  const first=ROUNDS.values().next().value;if(first)setOpen(first,true);
}
async function openRun(id){
  show('compare');let th=ROUNDS.get(id);
  if(!th){const d=await api('/api/run/'+encodeURIComponent(id)),turns=d.turns||[d],last=turns[turns.length-1];
    th=makeRound(norm({...d,nturns:turns.length,last_winner:last.winner,st:(last.outputs||[]).map(o=>o.tool+':'+o.status).join('|')}));
    feed.prepend(th.el);$('#empty').hidden=true}
  for(const x of ROUNDS.values())if(x.open&&x!==th)setOpen(x,false);
  setOpen(th,true);th.el.scrollIntoView({behavior:'smooth',block:'start'});
}

/* ---------- Reader mode ---------- */
const READER={r:null,t:null};
$('#rraw').innerHTML=svg(I.code);$('#rcopy').innerHTML=svg(I.copy);$('#rclose').innerHTML=svg(I.close);
function openReader(r,t){READER.r=r;READER.t=t;$('#reader').hidden=false;document.documentElement.classList.add('lock');renderReader(true);$('#rdoc').focus()}
function closeReader(){READER.r=null;$('#reader').hidden=true;document.documentElement.classList.remove('lock')}
function renderReader(reset){const {r,t}=READER;if(!r)return;const s=r.S[t],doc=$('#rdoc'),y=doc.scrollTop;
  $('#rtabs').innerHTML=r.tools.map(x=>`<button class="rtab${x===t?' on':''}" data-t="${esc(x)}" style="--c:${esc(color(x))}"><span class="dot"></span>${esc(tname(x))}<small>${esc(modelText(r,x))}${r.S[x]?.effort?' '+esc(r.S[x].effort):''}</small></button>`).join('');
  $('#rq').textContent=r.meta.prompt;doc.innerHTML=content(s,t);decorate(doc);doc.scrollTop=reset?0:y;$('#rraw').setAttribute('aria-pressed',s.raw)}
function readerStep(d){const {r,t}=READER,i=r.tools.indexOf(t);READER.t=r.tools[(i+d+r.tools.length)%r.tools.length];renderReader(true)}
$('#rtabs').onclick=e=>{const b=e.target.closest('.rtab');if(b){READER.t=b.dataset.t;renderReader(true)}};
$('#rclose').onclick=closeReader;
$('#reader').onclick=e=>{if(e.target.id==='reader')closeReader()};
$('#rraw').onclick=()=>{const s=READER.r.S[READER.t];s.raw=!s.raw;paint(READER.r,READER.t);renderReader(false)};
$('#rcopy').onclick=e=>copyText(clean(READER.r.S[READER.t].out),e.currentTarget);
document.addEventListener('keydown',e=>{if($('#reader').hidden)return;
  if(e.key==='Escape')closeReader();else if(e.key==='ArrowRight')readerStep(1);else if(e.key==='ArrowLeft')readerStep(-1)});
document.addEventListener('click',e=>{
  const a=e.target.closest('[data-go]');if(a){e.preventDefault();closeReader();show(a.dataset.go);return}
  const lb=e.target.closest('[data-login]');if(lb){e.preventDefault();post('/api/login/'+encodeURIComponent(lb.dataset.login)).then(()=>flash(lb,T('e.opened'))).catch(toast)}
});

/* ---------- History ---------- */
async function loadHistory(){
  const d=await api(`/api/history?q=${encodeURIComponent($('#hq').value)}&tag=${encodeURIComponent($('#htag').value)}`);
  $('#hlist').innerHTML=d.runs.map(r=>`<li class="hitem"><div class="hmain"><div class="hq">${esc(r.prompt)}</div>
    <div class="hmeta"><time>${fmtTime(r.created_at)}</time>${r.tag?`<span class="chip">${esc(r.tag)}</span>`:''}
    ${r.nturns>1?`<span class="chip">${T('rounds',r.nturns)}</span>`:''}${(r.attachments||[]).length?`<span class="chip">📎 ${r.attachments.length}</span>`:''}${(r.last_winner||r.winner)?`<span class="chip win">${winText(r.last_winner||r.winner)}</span>`:''}<span>${esc(r.scores||T('h.unrated'))}</span></div></div>
    <div class="hact"><button class="btn sm" data-a="open" data-id="${esc(r.id)}">${T('h.open')}</button><button class="btn sm ghost" data-a="del" data-id="${esc(r.id)}">${T('h.del')}</button></div></li>`).join('')
    ||`<li class="hitem" style="color:var(--muted)">${T('h.none')}</li>`;
}
$('#hlist').onclick=async e=>{const b=e.target.closest('button');if(!b)return;const id=b.dataset.id;
  if(b.dataset.a==='open')openRun(id).catch(toast);
  else if(confirm(T('h.confirm'))){try{await post('/api/delete/'+encodeURIComponent(id))}catch(err){toast(err);return}const r=ROUNDS.get(id);if(r){r.el.remove();ROUNDS.delete(id)}loadHistory()}};
let hqT;$('#hq').oninput=()=>{clearTimeout(hqT);hqT=setTimeout(loadHistory,250)};$('#htag').onchange=loadHistory;

/* ---------- Stats ---------- */
async function loadStats(){
  const d=await api(`/api/stats?tag=${encodeURIComponent($('#stag').value)}&by=${$('#sby').value}`);
  $('#stotal').textContent=T('s.total',d.total.n||0,d.total.judged||0);
  const pct=(a,b)=>b?Math.round(a/b*100)+'%':'—',by=$('#sby').value==='model';
  $('#stable').innerHTML='<tr>'+['s.tool','s.n','s.ok','s.avg','s.rated','s.best','s.win','s.secs','s.chars'].map(k=>`<th>${T(k)}</th>`).join('')+'</tr>'+
    (d.tools.map(r=>`<tr><td class="tool" style="--c:${esc(color(r.tool))}"><span class="dot"></span>${esc(tname(r.tool))}${by?`<small>${esc(modelLabel(r.tool,r.model))}${r.effort?'，effort '+esc(r.effort):''}</small>`:''}</td>
    <td>${r.n}</td><td>${pct(r.ok,r.n)}</td><td>${r.score!=null?r.score.toFixed(2)+`<span class="meter"><i style="width:${r.score/5*100}%"></i></span>`:'—'}</td>
    <td>${r.rated}</td><td>${r.wins||0}</td><td>${pct(r.wins||0,r.judged)}</td><td>${r.secs!=null?r.secs.toFixed(1)+'s':'—'}</td><td>${r.chars!=null?Math.round(r.chars):'—'}</td></tr>`).join('')
    ||`<tr><td colspan="9" style="color:var(--muted);text-align:left">${T('s.none')}</td></tr>`);
  renderJudgeStats(d);
}
$('#stag').onchange=loadStats;$('#sby').onchange=loadStats;
function renderJudgeStats(d){
  const box=$('#sjudge');if(!CFG.judge){box.innerHTML='';return}const name=esc(tname(CFG.judge));
  if(!(d.judge||[]).length){box.innerHTML=`<h3>${esc(T('sj.title',tname(CFG.judge)))}</h3><p class="note-s" style="margin:0">${esc(T('sj.empty',tname(CFG.judge)))}</p>`;return}
  const a=d.agree||{};
  box.innerHTML=`<h3>${esc(T('sj.title',tname(CFG.judge)))}<span class="note-s" style="font-weight:400;margin-left:10px">${esc(a.total?T('sj.agree',tname(CFG.judge),a.agree||0,a.total,Math.round((a.agree||0)/a.total*100)):T('sj.agreeEmpty'))}</span></h3>
  <table class="grid"><tr><th>${T('s.tool')}</th><th>${esc(T('sj.avg',tname(CFG.judge)))}</th><th>${T('sj.n')}</th><th>${esc(T('sj.best',tname(CFG.judge)))}</th></tr>${d.judge.map(r=>`<tr><td class="tool" style="--c:${esc(color(r.tool))}"><span class="dot"></span>${esc(tname(r.tool))}</td>
    <td>${r.avg!=null?r.avg.toFixed(2)+`<span class="meter"><i style="width:${r.avg/5*100}%"></i></span>`:'—'}</td><td>${r.n}</td><td>${r.best||0}</td></tr>`).join('')}</table>`;
}

/* ---------- Setup ---------- */
let jobT=0;
function connBadge(t){
  const map={ready:[T('e.ready'),'ok'],auth_required:[T('e.authRequired'),'warn'],offline:[T('e.offline'),'bad'],
    timeout:[T('e.timeout'),'warn'],missing:[T('e.missing'),'bad']};
  const [lab,cls]=map[t.conn]||[t.path?T('e.ok'):T('e.missing'),t.path?'ok':'bad'];
  return `<span class="state ${cls}">${esc(lab)}</span>${t.conn_detail?`<div class="sdetail">${esc(t.conn_detail)}</div>`:''}`;
}
async function loadEnv(){
  $('#etable').innerHTML=`<tr><td style="color:var(--muted)">${T('e.checking')}</td></tr>`;
  let d;try{d=await api('/api/doctor')}catch(e){$('#etable').innerHTML=`<tr><td>${esc(e)}</td></tr>`;return}
  for(const t of d.tools||[])if(t.conn)HEALTH[t.name]={state:t.conn,detail:t.conn_detail||''};
  renderLanes();
  CFG.models_refreshing=true;modelsLater(0);
  $('#envNode').textContent=(d.node?T('e.node',d.node):T('e.noNode'))+T('e.where');
  $('#etable').innerHTML='<tr>'+['e.tool','e.status','e.ver','e.path','e.act'].map(k=>`<th>${T(k)}</th>`).join('')+'</tr>'+d.tools.map(t=>{const job=d.jobs[t.name]||{};
    if(t.api)return `<tr data-openai-row${SHOW_OPENAI?'':' hidden'}><td class="tool" style="--c:${esc(color(t.name))}"><span class="dot"></span>${esc(tname(t.name))}</td>
      <td><span class="state ${t.ready?'ok':'bad'}">${T(t.ready?'e.ready':'lane.apiKey')}</span></td>
      <td>${esc(t.version)}</td><td class="path">${esc(t.path)}</td><td>${esc(T('lane.apiSetup'))}</td></tr>`;
    const hint=t.hint||'';
    const loginCls=t.conn==='auth_required'?'btn sm primary':'btn sm';
    const act=t.path?(t.login?`<button class="${loginCls}" data-a="login" data-t="${esc(t.name)}">${T('e.login')}</button><div class="hint">${esc(hint)}</div>`:'—')
      :(t.install?`<button class="btn sm primary" data-a="install" data-t="${esc(t.name)}" ${job.running?'disabled':''}>${job.running?T('e.installing'):T('e.install')}</button>`:'—');
    return `<tr><td class="tool" style="--c:${esc(color(t.name))}"><span class="dot"></span>${esc(tname(t.name))}${t.role==='judge'?`<small>${T('e.judge')}</small>`:''}</td>
      <td>${connBadge(t)}</td><td>${esc(t.version||'—')}</td>
      <td class="path">${esc(t.path||T('e.missingExe',t.exe))}</td><td>${act}</td></tr>`}).join('');
  $('#epath').textContent=d.path.split(':').join('\n');renderJobs(d.jobs);
}
function renderJobs(jobs){
  $('#ejobs').innerHTML=Object.entries(jobs).map(([t,j])=>`<h4>${esc(T('e.job',tname(t),j.running?T('e.running'):j.ok?T('e.done'):T('e.failed')))}</h4><pre class="joblog">${esc(j.log)}</pre>`).join('');
  $$('#ejobs .joblog').forEach(p=>p.scrollTop=p.scrollHeight);clearTimeout(jobT);
  if(Object.values(jobs).some(j=>j.running))jobT=setTimeout(async()=>{const j=await api('/api/jobs');Object.values(j).some(x=>x.running)?renderJobs(j):loadEnv()},1500);
}
$('#etable').onclick=async e=>{const b=e.target.closest('button');if(!b)return;const t=b.dataset.t;
  try{if(b.dataset.a==='install'){b.disabled=true;b.textContent=T('e.installing');await post('/api/install/'+t);renderJobs(await api('/api/jobs'))}
  else{await post('/api/login/'+t);flash(b,T('e.opened'))}}catch(err){toast(err);loadEnv()}};
$('#recheck').onclick=loadEnv;

/* ---------- Navigation and startup ---------- */
function show(v){$$('nav button').forEach(b=>b.classList.toggle('on',b.dataset.v===v));
  for(const x of ['compare','history','stats','env'])$('#v-'+x).hidden=x!==v;
  if(v==='history')loadHistory();if(v==='stats')loadStats();if(v==='env')loadEnv()}
$$('nav button').forEach(b=>b.onclick=()=>show(b.dataset.v));
async function refreshTags(){try{CFG.tags=(await api('/api/config')).tags}catch(e){}
  $('#tagList').innerHTML=CFG.tags.map(t=>`<option value="${esc(t)}">`).join('');
  for(const id of ['#htag','#stag']){const v=$(id).value;$(id).innerHTML=`<option value="">${T('allTags')}</option>`+CFG.tags.map(t=>`<option>${esc(t)}</option>`).join('');$(id).value=v}}
setInterval(()=>api('/api/ping').catch(()=>{}),60000);
$('#quit').onclick=()=>{if(!confirm(T('quit.confirm')))return;
  post('/api/shutdown').catch(()=>{}).finally(()=>{for(const r of ROUNDS.values())r.es&&r.es.close();
    document.body.innerHTML=`<p style="padding:64px;font-size:15px;line-height:1.8">${T('quit.done')}</p>`})};
(async()=>{
  applyI18n();
  if(studio)initStudio();
  try{CFG=await api('/api/config')}catch(e){toast(e);return}
  const saved=ls.get('arenaSel',{});CUSTOM=ls.get('arenaCustom',{});
  for(const t of CFG.order)SEL[t]={on:CFG.tools[t].ready!==false&&(saved[t]?.on??CFG.tools[t].default_on??true),model:saved[t]?.model??'',effort:saved[t]?.effort??''};
  if((CFG.judge_choices||[]).length){  // Setup page: which tool scores the answers (Grok by default)
    const sel=$('#judgeTool');$('#judgePref').hidden=false;sel.setAttribute('aria-label',T('e.judgeTool'));
    sel.innerHTML=CFG.judge_choices.map(t=>`<option value="${esc(t)}"${t===CFG.judge?' selected':''}>${esc(tname(t)+(t===CFG.judge_default?T('e.judgeDefault'):''))}</option>`).join('');
    sel.onchange=async()=>{
      const prev=CFG.judge;sel.disabled=true;
      try{const d=await post('/api/settings',{judge_tool:sel.value});CFG.judge=d.judge_tool;JSEL.model='';ls.set('arenaJudge',JSEL);renderJudgeOpt()}
      catch(e){sel.value=prev;toast(e)}
      finally{sel.disabled=false}
    };
  }
  if(CFG.desktop_sync?.available){  // Setup page: add new Claude sessions to the Claude Desktop sidebar
    const sw=$('#desktopSync');$('#desktopPref').hidden=false;sw.checked=!!CFG.desktop_sync.on;
    $('#desktopSyncNote').textContent=T('e.desktopSyncNote',CFG.desktop_sync.folder);
    sw.onchange=()=>post('/api/settings',{desktop_sync:sw.checked}).then(d=>{CFG.desktop_sync.on=d.desktop_sync}).catch(e=>{sw.checked=!sw.checked;toast(e)});
  }
  if(CFG.codex_desktop_open?.available){
    const sw=$('#codexDesktopOpen');
    $('#codexDesktopPref').hidden=false;
    sw.checked=!!CFG.codex_desktop_open.on;
    sw.onchange=async()=>{
      const selected=sw.checked;
      sw.disabled=true;
      try{
        const d=await post('/api/settings',{codex_desktop_open:selected});
        sw.checked=!!d.codex_desktop_open;
      }catch(e){sw.checked=!selected;toast(e)}
      finally{sw.disabled=false}
    };
  }
  if(CFG.antigravity_desktop_sync?.available){
    const sw=$('#antigravityDesktopSync');
    $('#antigravityDesktopPref').hidden=false;
    sw.checked=!!CFG.antigravity_desktop_sync.on;
    $('#antigravityDesktopSyncNote').textContent=T('e.antigravityDesktopSyncNote',CFG.antigravity_desktop_sync.folder);
    sw.onchange=async()=>{
      const selected=sw.checked;
      sw.disabled=true;
      try{
        const d=await post('/api/settings',{antigravity_desktop_sync:selected});
        CFG.antigravity_desktop_sync.on=!!d.antigravity_desktop_sync;
        sw.checked=CFG.antigravity_desktop_sync.on;
      }catch(e){sw.checked=!selected;toast(e)}
      finally{sw.disabled=false}
    };
  }
  if(SEL.openai){
    const setting=$('#showOpenai');
    $('#openaiPreference').hidden=false;
    $('#openaiKeyNote').hidden=CFG.tools.openai.ready!==false;
    setting.checked=SHOW_OPENAI;
    if(!SHOW_OPENAI)SEL.openai.on=false;
    setting.onchange=()=>{
      SHOW_OPENAI=setting.checked;
      ls.set('arenaShowOpenai',SHOW_OPENAI);
      SEL.openai.on=false;
      ls.set('arenaSel',SEL);
      const row=$('[data-openai-row]');
      if(row)row.hidden=!SHOW_OPENAI;
      renderLanes();
    };
  }
  JSEL={model:'',auto:false,...ls.get('arenaJudge',{})};
  CHAT=ls.get('arenaChat',true);$('#chatMode').checked=CHAT;$('#chatOpt').title=T('chat.title');
  $('#chatMode').onchange=e=>{CHAT=e.target.checked;ls.set('arenaChat',CHAT)};
  modelsLater(0);ppInit();
  COMPOSER_ATT=makeAttacher($('#atts'),$('#attInput'),$('.composer'),$('#attBtn'));
  renderLanes();refreshHealth(false);renderJudgeOpt();refreshTags();loadFeed().catch(toast);$('#prompt').focus();
})();
</script></body></html>
"""


def kill_all():
    for run in list(RUNS.values()):
        run.cancelled = True
        for p in run.procs.values():
            if p.poll() is None:
                kill(p)


def shutdown():
    time.sleep(0.3)
    kill_all()
    if SRV:
        SRV.shutdown()


def idle_watchdog():
    while True:
        time.sleep(30)
        busy = any(not r.finished_at for r in list(RUNS.values()))  # a copy: request threads add and remove rounds meanwhile
        if not busy and time.time() - LAST_SEEN > IDLE_SECS:
            print(f"Idle for {IDLE_SECS}s, exiting")
            shutdown()
            return


def main():
    global SRV
    with DB_LOCK:
        c = sqlite3.connect(DB_PATH)
        c.executescript(SCHEMA)
        migrate(c)
        c.close()
    load_cfg()
    cleanup_staging()
    start_refresh_models()
    start_refresh_health()
    srv = SRV = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    srv.daemon_threads = True
    if IDLE_EXIT:
        threading.Thread(target=idle_watchdog, daemon=True).start()
    url = f"http://127.0.0.1:{PORT}/"
    print(f"AI Arena running at {url}\nConfig: {CFG_PATH}\nData: {DB_PATH}\nPATH: {PATH_CACHE}\nPress Ctrl+C to quit", flush=True)
    if "--no-open" not in sys.argv:
        threading.Timer(0.6, webbrowser.open, [url]).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    kill_all()
    print("Stopped")


if __name__ == "__main__":
    main()
