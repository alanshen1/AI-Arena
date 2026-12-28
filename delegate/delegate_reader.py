"""The one file-reading tool a read-tier call of a CLI without its own gets.

A tiny MCP server on stdin/stdout (newline-delimited JSON-RPC 2.0). It offers a
single tool, ``read_file``, and serves regular files below ONE directory: the
call's material copy. It is started by the CLI inside the call's OS sandbox, so
the sandbox is the outer boundary and this file is the inner one: it keeps the
tool away from what the sandbox must leave readable in the call directory (the
projected credential, the prompt, the profile).

Standard library only, no imports from this package: the engine copies this file
into the call directory and runs it with ``python -I -S -B``.
"""
import json
import os
import stat
import sys

SERVER_NAME = "arena_material"
TOOL_NAME = "read_file"
PROTOCOL = "2025-06-18"
MAX_LINES = 2000                 # lines per reply unless ``limit`` asks for fewer
MAX_CHARS = 200000               # and never more text than this in one reply
MAX_FILE_BYTES = 64 * 1024 * 1024

TOOL = {
    "name": TOOL_NAME,
    "title": "Read a material file",
    "description": ("Read one text file of this task's material. `path` is a path from view_files, or the "
                    "same path below the view directory. Long files come in parts: pass `offset` (first "
                    "line, from 1) and `limit` (number of lines) to read the next part. Nothing outside "
                    "the material can be read."),
    "inputSchema": {
        "type": "object",
        "properties": {"path": {"type": "string"},
                       "offset": {"type": "integer", "minimum": 1},
                       "limit": {"type": "integer", "minimum": 1}},
        "required": ["path"],
        "additionalProperties": False},
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
                    "openWorldHint": False},
}


class Refused(Exception):
    pass


def resolve(root, path):
    """The real path of a regular file below ``root``, or Refused. ``root`` is already real."""
    if not isinstance(path, str) or not path or "\0" in path:
        raise Refused("path must be a non-empty string")
    full = path if os.path.isabs(path) else os.path.join(root, path)
    real = os.path.realpath(full)
    if not real.startswith(root + os.sep):
        raise Refused("outside the material")
    return real


def read_file(root, args):
    if not isinstance(args, dict):
        raise Refused("arguments must be an object")
    real = resolve(root, args.get("path"))
    offset, limit = args.get("offset", 1), args.get("limit", MAX_LINES)
    for value in (offset, limit):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise Refused("offset and limit must be integers from 1")
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise Refused("no such file in the material")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Refused("not a regular file")
        if info.st_size > MAX_FILE_BYTES:
            raise Refused("file too large")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read(MAX_FILE_BYTES + 1)
    finally:
        os.close(fd)
    if b"\0" in data[:8192]:
        raise Refused("not a text file")
    lines = data.decode("utf-8", "replace").splitlines(True)
    total = len(lines)
    part, used = [], 0
    for line in lines[offset - 1:offset - 1 + min(limit, MAX_LINES)]:
        if part and used + len(line) > MAX_CHARS:
            break
        part.append(line[:MAX_CHARS])
        used += len(part[-1])
    text = "".join(part)
    last = offset - 1 + len(part)
    if offset > 1 or last < total:
        if text and not text.endswith("\n"):
            text += "\n"
        text += "[lines %d-%d of %d%s]" % (offset if part else 0, last if part else 0, total,
                                           "; read on with offset=%d" % (last + 1) if last < total and part else "")
    return text


def handle(root, message):
    """The reply to one JSON-RPC message, or None for a notification."""
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    method, mid = message.get("method"), message.get("id")
    if "id" not in message or not isinstance(method, str):
        return None                                   # a notification, or a reply to nothing we asked
    params = message.get("params") if isinstance(message.get("params"), dict) else {}

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def fail(code, text):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    if method == "initialize":
        wanted = params.get("protocolVersion")
        return ok({"protocolVersion": wanted if isinstance(wanted, str) and wanted else PROTOCOL,
                   "capabilities": {"tools": {}},
                   "serverInfo": {"name": SERVER_NAME, "version": "1"}})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": [TOOL]})
    if method == "tools/call":
        if params.get("name") != TOOL_NAME:
            return fail(-32602, "unknown tool")
        try:
            return ok({"content": [{"type": "text", "text": read_file(root, params.get("arguments") or {})}],
                       "isError": False})
        except Refused as exc:
            return ok({"content": [{"type": "text", "text": "DENIED: %s" % exc}], "isError": True})
    return fail(-32601, "method not found")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        return 2
    root = os.path.realpath(argv[0])
    if not os.path.isdir(root):
        return 2
    out = sys.stdout.buffer
    for raw in sys.stdin.buffer:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = handle(root, message)
        if reply is not None:
            out.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
            out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
