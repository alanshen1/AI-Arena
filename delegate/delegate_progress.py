"""Activity log of a running call (§6.4, §10.1; M51513-001).

While a call runs, each line its tool writes to stdout becomes one line here: the time since
the call started, the kind of event, and the size of the line. Nothing of the line's content
is copied. What a tool prints is the model's words, file paths and session details, and the
check for an echoed credential can only run after the call has ended; a line built from an
identifier and two numbers needs neither. The kind is taken from a few keys the CLIs use for
event names, and only when the value looks like a name.
"""
import json
import os
import re

NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]{0,39}")
KINDS_MAX, BLOCKS_MAX = 4, 8


def _name(value):
    return value if isinstance(value, str) and NAME.fullmatch(value) else None


def _kinds(event):
    """Event names of one JSON line across Claude, Codex and Antigravity stream-json schemas."""
    found = [_name(event.get("type")), _name(event.get("subtype")), _name(event.get("event"))]
    item, message = event.get("item"), event.get("message")
    if isinstance(item, dict):
        found.append(_name(item.get("type")))
    step = event.get("step_update")
    if isinstance(step, dict):
        found.append(_name(step.get("step_type")))
        found.append(_name(step.get("tool_name")))
    res = event.get("result")
    if isinstance(res, dict):
        found.append(_name(res.get("status")))
    blocks = message.get("content") if isinstance(message, dict) else None
    for block in blocks[:BLOCKS_MAX] if isinstance(blocks, list) else []:
        if isinstance(block, dict):
            found.append(_name(block.get("type")))
            if block.get("type") == "tool_use":
                found.append(_name(block.get("name")))
    out = []
    for name in found:
        if name and name not in out:
            out.append(name)
    return out[:KINDS_MAX]


def activity_line(raw, elapsed, markers=()):
    """One log line for one stdout line, or None for a blank one. ASCII, ends with a newline."""
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return None
    kind = "text"
    if text[0] in "{[":
        try:
            event = json.loads(text)
            kind = "/".join(_kinds(event)) if isinstance(event, dict) else ""
            kind = kind or "json"
        except ValueError:
            pass
    if any(m and m in kind for m in markers):
        kind = "withheld"
    seconds = max(0, int(elapsed))
    return ("%02d:%02d %s %dB\n" % (seconds // 60, seconds % 60, kind, len(raw))).encode("ascii")


class ActivityLog:
    """Follows a call's stdout file and appends to the log file. Not thread-safe: one caller at a time."""

    def __init__(self, source, target, started, clock, markers=()):
        self.source, self.target = str(source), str(target)
        self.started, self.clock, self.markers = started, clock, tuple(markers or ())
        self.offset, self.partial, self.written = 0, b"", 0

    def pump(self, final=False):
        """Take what stdout has gained. A line still being written waits for its newline, unless
        the call is over. Returns the log's length: every byte of it is a whole line, on disk."""
        try:
            with open(self.source, "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            data = b""
        self.offset += len(data)
        lines = (self.partial + data).split(b"\n")
        self.partial = lines.pop()
        if final and self.partial:
            lines.append(self.partial)
            self.partial = b""
        elapsed = self.clock() - self.started
        out = b"".join(filter(None, (activity_line(line, elapsed, self.markers) for line in lines)))
        if out:
            with open(self.target, "ab") as f:
                f.write(out)
                f.flush()
                os.fsync(f.fileno())
            self.written += len(out)
        return self.written
