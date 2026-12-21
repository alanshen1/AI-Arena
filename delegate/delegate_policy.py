"""Pure validation rules: team configuration, plans, pattern shapes, budget
estimates and digests (spec §2.1, §3.2, §3.6, §6.2, §7, §7.1).

Nothing here touches the database, the network or a model.
"""
import hashlib
import json

from . import PHASE

ROLE_KEYS = ("Orchestrator", "Subagents", "Coordinator", "Synthesizer")
SINGLE_ROLES = ("Orchestrator", "Coordinator", "Synthesizer")
FORMAL_TOOLS = ("claude", "codex", "antigravity")
OPTIONAL_TOOLS = ("grok", "openai")
KNOWN_TOOLS = FORMAL_TOOLS + OPTIONAL_TOOLS      # the key "gemini" is reserved, not accepted
COST_CLASSES = ("standard", "scarce")
REVIEW_MODES = ("strict", "writes_only", "off")
ACCESS_VALUES = ("text_only", "read_files", "edit_files", "run_commands")
DEFAULT_MODEL = "default"
MAX_SLOTS = 8
MAX_TASKS = 8
PLAN_BYTES_MAX = 64 * 1024
TITLE_MAX = 120
BRIEF_BYTES_MAX = 8 * 1024

PATTERNS = ("auto", "pipeline", "parallel", "routing", "supervisor", "handoff",
            "group_chat", "blackboard", "magentic")
P1_PATTERNS = ("auto", "pipeline", "parallel", "routing", "group_chat", "blackboard")
PATTERN_NEEDS = {"supervisor": "needs_p2_review", "handoff": "needs_p2_coordination",
                 "magentic": "needs_p2_coordination"}
GROUP_CHAT_DEFAULT = {"participants": 3, "rounds": 2}


class PolicyError(Exception):
    """A request that must be answered with a stable error code."""

    def __init__(self, code, message, *, status=422, details=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details or {}


def invalid(message, **details):
    return PolicyError("PLAN_INVALID", message, details=details)


# ---------------------------------------------------------------- digest
def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- team configuration
def default_team():
    """D16 and D17: the team loaded when nothing has been saved."""
    slot = lambda n: {"slot_id": "slot-%d" % n, "label": "Subagent %02d" % n, "tool": "claude",
                      "model": "opus", "effort": "default", "cost_class": "standard", "tag": ""}
    return {
        "Orchestrator": {"tool": "claude", "model": "fable", "effort": "default",
                         "cost_class": "standard"},
        "Subagents": [slot(1), slot(2), slot(3)],
        "Coordinator": {"tool": "antigravity", "model": "gemini-4-neon-high", "effort": "high",
                        "cost_class": "standard"},
        "Synthesizer": {"tool": "codex", "model": "default", "effort": "default",
                        "cost_class": "standard"},
    }


def _uniform(tool, model, effort="default"):
    role = {"tool": tool, "model": model, "effort": effort, "cost_class": "standard"}
    team = default_team()
    for key in SINGLE_ROLES:
        team[key] = dict(role)
    for slot in team["Subagents"]:
        slot.update(tool=tool, model=model, effort=effort)
    return team


def builtin_presets():
    """D24: built-in presets ship in P1. Presets hold values, never slot ids.

    Only "default" is fixed by the spec (D16). The model choices of the other
    four are provisional starting points; applying a preset always re-checks
    capability, authorization and budget.
    """
    mixed = default_team()
    mixed["Coordinator"] = {"tool": "claude", "model": "opus", "effort": "default",
                            "cost_class": "standard"}
    for slot in mixed["Subagents"]:
        slot.update(tool="codex", model="default", effort="default")
    presets = {
        "default": default_team(),
        "all_claude": _uniform("claude", "opus"),
        "all_codex": _uniform("codex", "default"),
        "all_antigravity": _uniform("antigravity", "gemini-4-neon-high", "high"),
        "claude_plan_codex_exec": mixed,
    }
    presets["all_claude"]["Orchestrator"]["model"] = "fable"
    out = {}
    for key, team in presets.items():
        slots = [{k: v for k, v in s.items() if k not in ("slot_id", "label")}
                 for s in team["Subagents"]]
        out[key] = dict(team, Subagents=slots)
    return out


# The models the team drawer offers when AI Arena has no fetched list for a tool. They only
# save typing: a role may name any other id.
BUILTIN_MODELS = {
    "claude": [("opus", "Opus 5.5"), ("fable", "Fable 5.2"), ("sonnet", "Sonnet 5.5"),
               ("haiku", "Haiku 5.5"), ("claude-opus-4-6", "Opus 4.6"),
               ("claude-fable-5-1", "Fable 5.1"), ("claude-haiku-4-5", "Haiku 4.5"),
               ("claude-sonnet-5", "Sonnet 5"), ("claude-opus-5", "Opus 5"), ("claude-fable-5", "Fable 5")],
    "codex": [("gpt-6.3-astra", "GPT-6.3 Astra"), ("gpt-6.2-sol", "GPT-6.2 Sol"),
              ("gpt-6.2-astra", "GPT-6.2 Astra"), ("gpt-6.1-sol", "GPT-6.1 Sol"),
              ("gpt-6.1-terra", "GPT-6.1 Terra"), ("gpt-6-luna", "GPT-6 Luna")],
    "antigravity": [("gemini-4-neon-high", "Gemini Neon (High)"), ("gemini-4-neon-xhigh", "Gemini Neon (XHigh)"),
                    ("gemini-4-neon-medium", "Gemini Neon (Medium)"), ("gemini-4-neon-low", "Gemini Neon (Low)")],
    "grok": [("grok-4.7", "Grok 4.7"), ("grok-4.5", "Grok 4.5")],
    "openai": [("gpt-6.3-astra", "GPT-6.3 Astra"), ("gpt-6.2-sol", "GPT-6.2 Sol"),
               ("gpt-6.2-astra", "GPT-6.2 Astra")],
}


def model_catalog(fetched=None):
    """Models to offer per tool, as ``{tool: [{"id", "label"}]}``.

    ``fetched`` is AI Arena's ``models_cache.json`` content (the lists the signed-in
    accounts may use). A tool it lists replaces the built-in list; bad entries are dropped.
    """
    fetched = fetched if isinstance(fetched, dict) else {}
    out = {}
    for tool in KNOWN_TOOLS:
        items, seen = [], set()
        for m in fetched.get(tool) if isinstance(fetched.get(tool), list) else []:
            mid = m.get("id") if isinstance(m, dict) else None
            if isinstance(mid, str) and mid and mid != DEFAULT_MODEL and mid not in seen:
                seen.add(mid)
                label = m.get("label")
                items.append({"id": mid, "label": label if isinstance(label, str) and label else mid})
        out[tool] = items or [{"id": i, "label": l} for i, l in BUILTIN_MODELS[tool]]
    return out


def is_gemini_model(model):
    return isinstance(model, str) and model.startswith("gemini-")


def antigravity_effort(model):
    """agy model ids embed the thinking level; never pass --effort on top."""
    for level in ("xhigh", "high", "medium", "low"):
        if model.endswith("-" + level):
            return level
    return "default"


def _role(value, where, extra=()):
    allowed = {"tool", "model", "effort", "cost_class", *extra}
    if not isinstance(value, dict):
        raise invalid("%s must be an object" % where, field=where)
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise invalid("unknown field in %s" % where, field="%s.%s" % (where, unknown[0]))
    tool = value.get("tool")
    if tool not in KNOWN_TOOLS:
        raise invalid("unknown tool in %s" % where, field=where + ".tool")
    model = value.get("model", DEFAULT_MODEL)
    if not isinstance(model, str) or not model:
        raise invalid("model must be a non-empty string", field=where + ".model")
    cost = value.get("cost_class", "standard")          # missing class is filled and shown
    if cost not in COST_CLASSES:
        raise invalid("cost_class must be standard or scarce", field=where + ".cost_class")
    effort = value.get("effort", "default")
    if not isinstance(effort, str) or not effort:
        raise invalid("effort must be a non-empty string", field=where + ".effort")
    if tool == "antigravity" and model != DEFAULT_MODEL:
        effort = antigravity_effort(model)
    return {"tool": tool, "model": model, "effort": effort, "cost_class": cost}


def normalize_roles(roles):
    """Validate a ``roles`` object and return its canonical snapshot.

    Raises PolicyError(PLAN_INVALID) with the offending field path.
    """
    if not isinstance(roles, dict):
        raise invalid("roles must be an object", field="roles")
    unknown = sorted(set(roles) - set(ROLE_KEYS) - {"tool_options"})
    if unknown:
        raise invalid("unknown role key", field=unknown[0])
    missing = [k for k in ROLE_KEYS if k not in roles]
    if missing:
        raise invalid("missing role", field=missing[0])

    out = {key: _role(roles[key], key) for key in SINGLE_ROLES}
    slots = roles["Subagents"]
    if not isinstance(slots, list) or not 1 <= len(slots) <= MAX_SLOTS:
        raise invalid("Subagents must hold 1 to %d slots" % MAX_SLOTS, field="Subagents")
    seen, norm = set(), []
    for i, slot in enumerate(slots):
        where = "Subagents[%d]" % i
        entry = _role(slot, where, extra=("slot_id", "label", "tag"))
        slot_id = slot.get("slot_id")
        if not isinstance(slot_id, str) or not slot_id or slot_id in seen:
            raise invalid("slot_id must be unique and non-empty", field=where + ".slot_id")
        seen.add(slot_id)
        tag = slot.get("tag", "")
        label = slot.get("label", "Subagent %02d" % (i + 1))
        if not isinstance(tag, str) or not isinstance(label, str):
            raise invalid("label and tag must be strings", field=where)
        norm.append({"slot_id": slot_id, "label": label, **entry, "tag": tag})
    out["Subagents"] = norm

    options = _tool_options(roles.get("tool_options"))
    if options:
        out["tool_options"] = options
    _check_cross_rules(out)
    return {key: out[key] for key in (*ROLE_KEYS, "tool_options") if key in out}


def _tool_options(value):
    """Only {"antigravity": {"gemini_only": bool}} exists. False equals omitted."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise invalid("tool_options must be an object", field="tool_options")
    for tool, opts in value.items():
        if tool != "antigravity" or not isinstance(opts, dict):
            raise invalid("unknown tool option", field="tool_options.%s" % tool)
        for name, flag in opts.items():
            if name != "gemini_only":
                raise invalid("unknown tool option", field="tool_options.%s.%s" % (tool, name))
            if not isinstance(flag, bool):
                raise invalid("gemini_only must be a boolean",
                              field="tool_options.antigravity.gemini_only")
    if value.get("antigravity", {}).get("gemini_only") is True:
        return {"antigravity": {"gemini_only": True}}
    return {}


def iter_roles(snapshot):
    """Yield (path, role dict) for the three single roles and every slot."""
    for key in SINGLE_ROLES:
        yield key, snapshot[key]
    for i, slot in enumerate(snapshot["Subagents"]):
        yield "Subagents[%d]" % i, slot


def gemini_only(snapshot):
    return snapshot.get("tool_options", {}).get("antigravity", {}).get("gemini_only") is True


def _check_cross_rules(snapshot):
    classes, scarce_tools = {}, set()
    for path, role in iter_roles(snapshot):
        key = (role["tool"], role["model"])
        if classes.setdefault(key, role["cost_class"]) != role["cost_class"]:
            raise invalid("same tool and model must share one cost_class", field=path + ".cost_class")
        if role["cost_class"] == "scarce":
            scarce_tools.add(role["tool"])
    filtered = gemini_only(snapshot)
    for path, role in iter_roles(snapshot):
        tool, model = role["tool"], role["model"]
        if model == DEFAULT_MODEL and (tool in scarce_tools or (filtered and tool == "antigravity")):
            raise invalid("Default is not allowed for this tool; pick an explicit model",
                          field=path + ".model", rule="default_forbidden")
        if filtered and tool == "antigravity" and not is_gemini_model(model):
            # D20: the filter is a hard model-family constraint.
            raise invalid("gemini_only is on; this model is not in the Gemini family",
                          field=path + ".model", rule="gemini_only")


def verification_requirements(snapshot):
    """D15: per role, whether the actual model must be verified, and why."""
    scarce_tools = {r["tool"] for _, r in iter_roles(snapshot) if r["cost_class"] == "scarce"}
    filtered = gemini_only(snapshot)
    out = []
    for path, role in iter_roles(snapshot):
        if role["tool"] in scarce_tools:
            reason = "scarce"
        elif filtered and role["tool"] == "antigravity":
            reason = "model_family_filter"
        else:
            reason = None
        out.append({"role": path, "tool": role["tool"], "required": reason is not None,
                    "reason": reason})
    return out


def scarce_minimum(snapshot, repairs=0):
    """Lowest scarce_limit accepted at creation: s(p) + s(z) (§7.1)."""
    s = lambda key: 1 if snapshot[key]["cost_class"] == "scarce" else 0
    return {"minimum": s("Orchestrator") + s("Synthesizer"),
            "prefill": s("Orchestrator") + s("Synthesizer") + repairs * s("Orchestrator")}


def validate_limits(call_limit, scarce_limit, snapshot):
    for name, value in (("call_limit", call_limit), ("scarce_limit", scarce_limit)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise invalid("%s must be an integer" % name, field=name)
    if call_limit < 3:
        raise invalid("call_limit must be at least 3", field="call_limit")
    if not 0 <= scarce_limit <= call_limit:
        raise invalid("scarce_limit must be between 0 and call_limit", field="scarce_limit")
    need = scarce_minimum(snapshot)["minimum"]
    if scarce_limit < need:
        raise PolicyError("SCARCE_BUDGET_INSUFFICIENT", "scarce_limit is below s(p) + s(z)",
                          details={"field": "scarce_limit", "minimum": need})


# ---------------------------------------------------------------- patterns
def pattern_catalog(phase=PHASE, snapshot=None, review_mode="off", coordination=False):
    """The ``patterns`` array of GET /api/delegate/capabilities."""
    slots = len(snapshot["Subagents"]) if snapshot else None
    out = []
    for key in PATTERNS:
        reason = None
        if phase == "P1" and key not in P1_PATTERNS:
            reason = PATTERN_NEEDS[key]
        elif slots is not None:
            need = 2 if key == "handoff" else GROUP_CHAT_DEFAULT["participants"] if key == "group_chat" else 1
            if slots < need:
                reason = "slots_short"
        if reason is None and key == "routing" and review_mode == "strict":
            reason = "conflicts_with_strict"
        if reason is None and key in ("supervisor", "handoff", "magentic") and not coordination:
            reason = "coordination_off"
        out.append({"id": key, "available": reason is None, "reason": reason,
                    "earliest_phase": "P1" if key in P1_PATTERNS else "P2"})
    return out


def normalize_pattern(pattern, params, snapshot, phase=PHASE):
    """Validate the pattern chosen at preflight. Returns (pattern, params or None)."""
    pattern = "auto" if pattern is None else pattern
    if pattern not in PATTERNS:
        raise invalid("unknown pattern", field="pattern")
    if pattern != "group_chat":
        if params is not None:
            raise invalid("pattern_params is only accepted for group_chat", field="pattern_params")
    else:
        params = dict(GROUP_CHAT_DEFAULT) if params is None else params
        if not isinstance(params, dict) or set(params) != {"participants", "rounds"}:
            raise invalid("pattern_params needs participants and rounds", field="pattern_params")
        p, r = params["participants"], params["rounds"]
        if any(isinstance(v, bool) or not isinstance(v, int) for v in (p, r)):
            raise invalid("participants and rounds must be integers", field="pattern_params")
        if not (2 <= p <= 4 and 2 <= r <= 4 and p * r <= MAX_TASKS):
            raise invalid("need 2-4 participants, 2-4 rounds and at most 8 tasks",
                          field="pattern_params")
        params = {"participants": p, "rounds": r}
    unmet = []
    if phase == "P1" and pattern not in P1_PATTERNS:
        unmet.append(PATTERN_NEEDS[pattern])
    slots = len(snapshot["Subagents"])
    need = 2 if pattern == "handoff" else params["participants"] if pattern == "group_chat" else 1
    if slots < need:
        unmet.append("slots_short:%d" % (need - slots))
    return pattern, params, unmet


def known_minimum_calls(pattern, params=None):
    """Minimum base calls already known at preflight, or None (§3.6)."""
    if pattern == "group_chat":
        return 2 + params["participants"] * params["rounds"]
    if pattern == "parallel":
        return 4
    return None


# ---------------------------------------------------------------- plans
TASK_FIELDS = {"id", "title", "brief", "depends_on", "slot_id", "requested_access", "verify",
               "acceptance_criteria", "deliverable", "materials", "material_paths", "edit_paths",
               "check_ids", "writes_files"}
MATERIAL_PATHS_MAX = 200
REQUIRED_TASK_FIELDS = ("id", "title", "brief", "depends_on", "slot_id", "requested_access",
                        "acceptance_criteria", "deliverable")
RESERVED_IDS = {"plan", "final", "synthesis", "orchestrator", "coordinator", "synthesizer"}


def _no_duplicate_keys(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise invalid("duplicate key in plan", field=key)
        out[key] = value
    return out


def unfence(text):
    """Models often wrap the one JSON object in a single Markdown code fence.
    That wrapper is removed; anything else around the object is still an error."""
    t = text.strip()
    if t.startswith("```") and t.endswith("```") and t.count("```") == 2:
        first, _, rest = t[3:-3].partition("\n")
        if first.strip().lower() in ("", "json"):
            return rest.strip()
    return t


_WS = " \t\r\n"
_JSON_ESCAPES = frozenset(('"', "\\", "/", "b", "f", "n", "r", "t"))
_HEX = frozenset("0123456789abcdefABCDEF")
_CTRL_ESC = {"\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _skip_ws(s, i):
    n = len(s)
    while i < n and s[i] in _WS:
        i += 1
    return i


def _after_closer_ok(s, i):
    j = _skip_ws(s, i)
    return j >= len(s) or s[j] in ",}]"


def _looks_like_key_colon(s, i):
    n = len(s)
    if i >= n or s[i] != '"':
        return False
    j = i + 1
    while j < n:
        ch = s[j]
        if ch == "\\":
            j += 2
            continue
        if ch in "\r\n":
            return False
        if ch == '"':
            k = _skip_ws(s, j + 1)
            return k < n and s[k] == ":"
        j += 1
    return False


def repair_json_strings(text, *, quote_parity=False):
    """Deterministic repair for common model slips inside JSON strings:
    unescaped double quotes, raw control characters, invalid backslash escapes,
    and trailing commas. Only intended as a fallback after strict json.loads()."""
    n = len(text)
    out = []
    stack = []
    i = 0

    def _strip_trailing_comma():
        k = len(out) - 1
        while k >= 0 and out[k] in _WS:
            k -= 1
        if k >= 0 and out[k] == ",":
            out.pop(k)

    def _mark_value_done():
        if stack:
            stack[-1][1] = "comma"

    def _can_close_string(pos, role, interior_quotes):
        j = _skip_ws(text, pos + 1)
        if j >= n:
            return not stack
        nx = text[j]
        if role == "key":
            return nx == ":"
        if role == "obj_val":
            if nx == "}":
                return _after_closer_ok(text, j + 1)
            if nx == ",":
                k = _skip_ws(text, j + 1)
                if k >= n:
                    return False
                if text[k] == "}":
                    return _after_closer_ok(text, k + 1)
                if not _looks_like_key_colon(text, k):
                    return False
                if quote_parity and "\n" not in text[j + 1:k] and (interior_quotes % 2 == 1):
                    return False
                return True
            return False
        if role == "arr_val":
            if nx == "]":
                return _after_closer_ok(text, j + 1)
            if nx == ",":
                k = _skip_ws(text, j + 1)
                if k >= n:
                    return False
                if text[k] == "]":
                    return _after_closer_ok(text, k + 1)
                if text[k] == '"':
                    has_nl = "\n" in text[j + 1:k]
                    return has_nl or (interior_quotes % 2 == 0)
                return text[k] in "{[-0123456789tfn"
            return False
        return False

    while i < n:
        ch = text[i]
        if ch in _WS:
            out.append(ch)
            i += 1
            continue
        if ch == "{":
            out.append(ch)
            stack.append(["{", "key"])
            i += 1
            continue
        if ch == "[":
            out.append(ch)
            stack.append(["[", "val"])
            i += 1
            continue
        if ch == "}":
            _strip_trailing_comma()
            out.append(ch)
            if stack and stack[-1][0] == "{":
                stack.pop()
            _mark_value_done()
            i += 1
            continue
        if ch == "]":
            _strip_trailing_comma()
            out.append(ch)
            if stack and stack[-1][0] == "[":
                stack.pop()
            _mark_value_done()
            i += 1
            continue
        if ch == ":":
            out.append(ch)
            if stack and stack[-1][0] == "{":
                stack[-1][1] = "val"
            i += 1
            continue
        if ch == ",":
            out.append(ch)
            if stack:
                stack[-1][1] = "key" if stack[-1][0] == "{" else "val"
            i += 1
            continue
        if ch == '"':
            role = "other"
            if stack:
                kind, st = stack[-1]
                if kind == "{" and st == "key":
                    role = "key"
                elif kind == "{" and st == "val":
                    role = "obj_val"
                elif kind == "[" and st == "val":
                    role = "arr_val"
            out.append('"')
            i += 1
            interior_quotes = 0
            while i < n:
                c = text[i]
                if c == "\\":
                    if i + 1 < n and text[i + 1] in _JSON_ESCAPES:
                        out.append(c)
                        out.append(text[i + 1])
                        i += 2
                        continue
                    if (i + 5 < n and text[i + 1] == "u"
                            and all(h in _HEX for h in text[i + 2:i + 6])):
                        out.append(text[i:i + 6])
                        i += 6
                        continue
                    out.append("\\\\")
                    i += 1
                    continue
                if ord(c) < 0x20:
                    out.append(_CTRL_ESC.get(c, "\\u%04x" % ord(c)))
                    i += 1
                    continue
                if c == '"':
                    if _can_close_string(i, role, interior_quotes):
                        out.append('"')
                        i += 1
                        break
                    out.append('\\"')
                    interior_quotes += 1
                    i += 1
                    continue
                out.append(c)
                i += 1
            if role == "key":
                if stack and stack[-1][0] == "{":
                    stack[-1][1] = "colon"
            else:
                _mark_value_done()
            continue
        out.append(ch)
        i += 1
        while i < n and text[i] not in _WS + ",}]":
            out.append(text[i])
            i += 1
        _mark_value_done()
    return "".join(out)


def loads_json_object(text, *, object_pairs_hook=None, info=None):
    """Parse one JSON object after unfencing; if strict json.loads fails on a
    braced object, fall back to deterministic string-escape repair.

    The repair guesses where a string with unescaped quotes ends, and a guess can
    be wrong when the text itself reads like an element boundary. So a caller
    that passes ``info`` is told (``info["repaired"] = True``) and must leave a
    trace of it; a clean parse never sets the flag."""
    cleaned = unfence(text)
    kw = {"object_pairs_hook": object_pairs_hook} if object_pairs_hook is not None else {}
    try:
        return json.loads(cleaned, **kw)
    except PolicyError:
        raise
    except RecursionError:                      # thousands of nested brackets: refuse, never crash the caller
        raise ValueError("JSON is nested too deeply")
    except ValueError:
        if not (cleaned.startswith("{") and cleaned.endswith("}")):
            raise
    for parity in (True, False):
        repaired = repair_json_strings(cleaned, quote_parity=parity)
        if repaired != cleaned:
            try:
                data = json.loads(repaired, **kw)
            except PolicyError:
                raise
            except RecursionError:
                raise ValueError("JSON is nested too deeply")
            except ValueError:
                continue
            if info is not None:
                info["repaired"] = True
            return data
    raise ValueError("invalid JSON object")


def parse_plan_text(text, info=None):
    """Size limit, then exactly one JSON object with no duplicate keys.
    ``info["repaired"]`` is set when the text only parsed after format repair."""
    if len(text.encode("utf-8")) > PLAN_BYTES_MAX:
        raise invalid("plan is larger than 64 KiB", field="plan")
    try:
        plan = loads_json_object(text, object_pairs_hook=_no_duplicate_keys, info=info)
    except PolicyError:
        raise
    except ValueError:
        raise invalid("plan is not a single JSON object", field="plan")
    if not isinstance(plan, dict):
        raise invalid("plan is not a JSON object", field="plan")
    return plan


def topological_order(tasks):
    """Kahn order, stable by plan position. Raises on a cycle."""
    remaining = {t["id"]: set(t["depends_on"]) for t in tasks}
    order = []
    while remaining:
        ready = [tid for tid, deps in remaining.items() if not deps]
        if not ready:
            raise invalid("dependency cycle", field="tasks", tasks=sorted(remaining))
        for tid in ready:
            order.append(tid)
            del remaining[tid]
        for deps in remaining.values():
            deps.difference_update(ready)
    return order


def validate_plan(plan, snapshot, *, pattern="auto", pattern_params=None, phase=PHASE,
                  review_mode="off", from_model=True):
    """Validate a parsed plan in the order of §3.2 and return it normalized.

    ``from_model`` is True for Orchestrator output, where ``pattern`` and
    ``coordination`` are unknown fields.
    """
    allowed_top = {"schema_version", "tasks"} | (set() if from_model else {"pattern", "coordination"})
    unknown = sorted(set(plan) - allowed_top)
    if unknown:
        raise invalid("unknown field in plan", field=unknown[0])
    if plan.get("schema_version") != 3 or isinstance(plan.get("schema_version"), bool):
        raise invalid("schema_version must be 3", field="schema_version")
    tasks = plan.get("tasks")
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= MAX_TASKS:
        raise invalid("a plan holds 1 to %d tasks" % MAX_TASKS, field="tasks")

    slot_ids = {s["slot_id"] for s in snapshot["Subagents"]}
    ids, norm = [], []
    for i, task in enumerate(tasks):
        where = "tasks[%d]" % i
        if not isinstance(task, dict):
            raise invalid("task must be an object", field=where)
        extra = sorted(set(task) - TASK_FIELDS)
        if extra:
            raise invalid("unknown field in task", field="%s.%s" % (where, extra[0]))
        for name in REQUIRED_TASK_FIELDS:
            if name not in task:
                raise invalid("missing task field", field="%s.%s" % (where, name))
        tid = task["id"]
        if not isinstance(tid, str) or not tid or tid.lower() in RESERVED_IDS or tid in ids:
            raise invalid("task id must be unique and not reserved", field=where + ".id")
        ids.append(tid)
        for name in ("title", "brief", "deliverable", "slot_id"):
            if not isinstance(task[name], str) or not task[name].strip():
                raise invalid("%s must be a non-empty string" % name, field="%s.%s" % (where, name))
        if len(task["title"]) > TITLE_MAX or len(task["brief"].encode("utf-8")) > BRIEF_BYTES_MAX:
            raise invalid("title or brief too long", field=where)
        criteria = task["acceptance_criteria"]
        if (not isinstance(criteria, list) or not criteria
                or any(not isinstance(c, str) or not c.strip() for c in criteria)):
            raise invalid("acceptance_criteria must be a non-empty list of strings",
                          field=where + ".acceptance_criteria")
        deps = task["depends_on"]
        if not isinstance(deps, list) or any(not isinstance(d, str) for d in deps):
            raise invalid("depends_on must be a list of task ids", field=where + ".depends_on")
        access = task["requested_access"]
        if (not isinstance(access, list) or not access
                or any(a not in ACCESS_VALUES for a in access) or len(set(access)) != len(access)):
            raise invalid("requested_access is invalid", field=where + ".requested_access")
        verify = task.get("verify", False)                # missing verify normalizes to false
        if not isinstance(verify, bool):
            raise invalid("verify must be a boolean", field=where + ".verify")
        if "writes_files" in task:
            legacy = task["writes_files"]
            if not isinstance(legacy, bool) or legacy != ("edit_files" in access):
                raise invalid("writes_files conflicts with requested_access",
                              field=where + ".writes_files")
        entry = {"id": tid, "title": task["title"], "brief": task["brief"],
                 "depends_on": list(deps), "slot_id": task["slot_id"],
                 "requested_access": list(access), "verify": verify,
                 "acceptance_criteria": list(criteria), "deliverable": task["deliverable"]}
        if "materials" in task:
            mats = task["materials"]
            if not isinstance(mats, list) or any(not isinstance(m, str) for m in mats):
                raise invalid("materials must be a list of group ids", field=where + ".materials")
            entry["materials"] = list(mats)
        if "material_paths" in task:                      # missing: the whole approved material; []: none
            wanted = task["material_paths"]
            if (not isinstance(wanted, list) or len(wanted) > MATERIAL_PATHS_MAX
                    or any(not isinstance(w, str) or not w.strip() or w.startswith(("/", "~"))
                           or ".." in w.split("/") for w in wanted)
                    or len(set(wanted)) != len(wanted)):
                raise invalid("material_paths must be a list of distinct relative paths",
                              field=where + ".material_paths")
            entry["material_paths"] = list(wanted)
        writes = "edit_files" in access
        for name in ("edit_paths", "check_ids"):
            if name in task:
                if phase == "P1" or not writes:
                    raise invalid("%s is only allowed on P2 write tasks" % name,
                                  field="%s.%s" % (where, name))
                entry[name] = task[name]
        norm.append(entry)

    known = set(ids)
    for i, task in enumerate(norm):
        where = "tasks[%d].depends_on" % i
        deps = task["depends_on"]
        if task["id"] in deps:
            raise invalid("task depends on itself", field=where)
        if len(set(deps)) != len(deps):
            raise invalid("duplicate dependency edge", field=where)
        if not set(deps) <= known:
            raise invalid("dependency does not exist", field=where)
    topological_order(norm)

    check_pattern_shape(norm, pattern, pattern_params)

    for i, task in enumerate(norm):
        where = "tasks[%d]" % i
        if task["slot_id"] not in slot_ids:
            raise invalid("slot does not exist in the approved team", field=where + ".slot_id")
        if phase == "P1":
            if task["verify"]:
                raise invalid("P1 has no automatic review; verify must be false",
                              field=where + ".verify")
            if set(task["requested_access"]) - {"text_only", "read_files"}:
                raise invalid("P1 is read-only", field=where + ".requested_access")
    if review_mode == "off" and any(t["verify"] for t in norm):
        raise invalid("review policy off conflicts with a task that needs review", field="tasks")
    return {"schema_version": 3, "tasks": norm}


def _shape(rule, message, tasks=()):
    return PolicyError("PLAN_INVALID", message,
                       details={"pattern_rule": rule, "tasks": list(tasks)})


def check_pattern_shape(tasks, pattern, params=None):
    """§3.6 shape rules. Local computation only; runs after the topology check."""
    n = len(tasks)
    if pattern in ("auto", "blackboard", "supervisor", "magentic"):
        return
    if pattern == "pipeline":
        roots = [t["id"] for t in tasks if not t["depends_on"]]
        if len(roots) != 1:
            raise _shape("pipeline.single_chain", "pipeline must have a single start task", roots or [tasks[0]["id"]])
        out_deg = {t["id"]: 0 for t in tasks}
        for task in tasks:
            deps = task["depends_on"]
            if len(deps) > 1:
                raise _shape("pipeline.single_chain", "each task depends only on the one before it",
                             [task["id"]])
            for d in deps:
                out_deg[d] += 1
                if out_deg[d] > 1:
                    raise _shape("pipeline.single_chain", "pipeline must not branch", [d, task["id"]])
    elif pattern in ("parallel", "routing"):
        if pattern == "parallel" and n < 2:
            raise _shape("parallel.count", "parallel needs 2 to 8 tasks")
        if pattern == "routing" and n > 3:
            raise _shape("routing.count", "routing allows 1 to 3 tasks")
        dependent = [t["id"] for t in tasks if t["depends_on"]]
        if dependent:
            raise _shape(pattern + ".no_dependencies", "tasks must not depend on each other", dependent)
        if pattern == "routing":
            slots = [t["slot_id"] for t in tasks]
            if len(set(slots)) != len(slots):
                raise _shape("routing.distinct_slots", "each task must use a different slot")
            needs_review = [t["id"] for t in tasks if t["verify"]]
            if needs_review:
                raise _shape("routing.no_review", "routing tasks are never reviewed", needs_review)
    elif pattern == "handoff":
        if n != 1:
            raise _shape("handoff.single_entry", "handoff starts with exactly one task")
    elif pattern == "group_chat":
        p, r = params["participants"], params["rounds"]
        if n != p * r:
            raise _shape("group_chat.count", "expected %d tasks" % (p * r))
        by_id = {t["id"]: t for t in tasks}
        depth = {}
        for tid in topological_order(tasks):
            deps = by_id[tid]["depends_on"]
            depth[tid] = 0 if not deps else 1 + max(depth[d] for d in deps)
        layers = [[] for _ in range(r)]
        for task in tasks:
            k = depth[task["id"]]
            if k >= r:
                raise _shape("group_chat.round_dependencies",
                             "task exceeds configured round count", [task["id"]])
            layers[k].append(task)
        if any(len(group) != p for group in layers):
            bad = [t["id"] for group in layers if len(group) != p for t in group]
            raise _shape("group_chat.round_dependencies",
                         "each round must have exactly %d tasks" % p, bad)
        base_slots = sorted(t["slot_id"] for t in layers[0])
        if len(set(base_slots)) != p:
            raise _shape("group_chat.slots", "slots must not repeat within a round")
        for k, group in enumerate(layers):
            if sorted(t["slot_id"] for t in group) != base_slots:
                raise _shape("group_chat.slots", "every round uses the same slot set",
                             [t["id"] for t in group])
            want = sorted(t["id"] for t in layers[k - 1]) if k else []
            for task in group:
                if sorted(task["depends_on"]) != want:
                    raise _shape("group_chat.round_dependencies",
                                 "each task depends on every task of the previous round",
                                 [task["id"]])
    else:
        raise invalid("unknown pattern", field="pattern")


def detect_shape(tasks):
    """Display-only hint for ``auto`` plans (§3.6 item 6)."""
    for name in ("pipeline", "parallel"):
        try:
            check_pattern_shape(tasks, name)
            return name
        except PolicyError:
            continue
    return None


# ---------------------------------------------------------------- budget estimate
def estimate(n, r=0, *, m=MAX_TASKS, append=False, repairs=0, k=0, c=0):
    """§7: B = 2 + N + R and U = B + 2R + 4A + P + K + C."""
    a = min(3, max(0, m - n)) if append else 0
    base = 2 + n + r
    return {"base": base, "upper": base + 2 * r + 4 * a + repairs + k + c, "append": a}
