"""v5.23.1: the read tier of Codex (D83). The CLI has no tool that only reads files and its
shell cannot be confined to a call, so a read call keeps every local tool off and gets one
MCP tool, served by ``delegate_reader`` from the call's material copy, inside the call's OS
sandbox. No model is called here.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from delegate import arena_delegate as engine_mod
from delegate import delegate_admission as admission
from delegate import delegate_reader as reader
from delegate.delegate_adapters import ClaudeAdapter, CodexAdapter
from delegate.delegate_runner import make_call_dir, sandbox_profile

J = lambda *events: "\n".join(json.dumps(e) for e in events).encode()
DONE = {"type": "turn.completed", "usage": {}}
READ = {"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "arena_material",
                                           "tool": "read_file", "status": "completed"}}
darwin = pytest.mark.skipif(sys.platform != "darwin", reason="seatbelt profile is macOS only")


def msg(text):
    return {"type": "item.completed", "item": {"id": "i", "type": "agent_message", "phase": "final_answer",
                                               "text": text}}


def codex(exe="/nonexistent/codex"):
    a = CodexAdapter(exe=exe, deny_ports=())
    a.version = lambda: "test"
    return a


def material(tmp_path):
    """A call directory with a material copy, a file beside it and what a call directory
    holds that no task may read."""
    call = make_call_dir(tmp_path / "call")
    root = call / "material"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "in.txt").write_text("INSIDE")
    (root / "long.txt").write_text("".join("line %d\n" % i for i in range(1, 5001)))
    (root / "bin.dat").write_bytes(b"\x00\x01\x02")
    (call / "home" / "auth.json").write_text("CREDENTIAL")
    (tmp_path / "outside.txt").write_text("OUTSIDE")
    (root / "link-out.txt").symlink_to(tmp_path / "outside.txt")
    (root / "link-cred.txt").symlink_to(call / "home" / "auth.json")
    return call, os.path.realpath(root)


# ---------------------------------------------------------------- M5231-001 (V366): the reader's own boundary
def test_the_reader_serves_the_material_and_nothing_else(tmp_path):
    call, root = material(tmp_path)
    assert reader.read_file(root, {"path": "docs/in.txt"}) == "INSIDE"
    assert reader.read_file(root, {"path": os.path.join(root, "docs", "in.txt")}) == "INSIDE"
    for path in ("../home/auth.json", str(call / "home" / "auth.json"), str(tmp_path / "outside.txt"),
                 "link-out.txt", "link-cred.txt", ".", "docs", "docs/../../prompt.txt", "missing.txt",
                 "bin.dat", "", "a\0b", None, 7):
        with pytest.raises(reader.Refused):
            reader.read_file(root, {"path": path})
    for bad in ({"offset": 0}, {"limit": 0}, {"offset": "1"}, {"limit": True}):
        with pytest.raises(reader.Refused):
            reader.read_file(root, dict({"path": "docs/in.txt"}, **bad))
    with pytest.raises(reader.Refused):
        reader.read_file(root, ["docs/in.txt"])


def test_a_long_file_comes_in_parts_that_say_where_to_read_on(tmp_path):
    _, root = material(tmp_path)
    first = reader.read_file(root, {"path": "long.txt"})
    assert first.startswith("line 1\n") and "line 2000\n" in first and "line 2001\n" not in first
    assert first.endswith("[lines 1-2000 of 5000; read on with offset=2001]")
    last = reader.read_file(root, {"path": "long.txt", "offset": 4999, "limit": 50})
    assert last == "line 4999\nline 5000\n[lines 4999-5000 of 5000]"
    assert reader.read_file(root, {"path": "long.txt", "offset": 9000}) == "[lines 0-0 of 5000]"


def test_the_reader_speaks_enough_of_the_protocol_and_offers_one_tool(tmp_path):
    _, root = material(tmp_path)
    ask = lambda method, params=None, mid=1: reader.handle(root, {"jsonrpc": "2.0", "id": mid, "method": method,
                                                                 "params": params or {}})
    init = ask("initialize", {"protocolVersion": "2099-01-01"})["result"]
    assert init["protocolVersion"] == "2099-01-01" and init["capabilities"] == {"tools": {}}
    assert init["serverInfo"]["name"] == CodexAdapter.READER_SERVER
    tools = ask("tools/list")["result"]["tools"]
    assert [t["name"] for t in tools] == ["read_file"] and tools[0]["annotations"]["readOnlyHint"] is True
    assert CodexAdapter.READ_TOOLS == {"mcp:%s/%s" % (reader.SERVER_NAME, reader.TOOL_NAME), "tool_call"}
    good = ask("tools/call", {"name": "read_file", "arguments": {"path": "docs/in.txt"}})["result"]
    assert good == {"content": [{"type": "text", "text": "INSIDE"}], "isError": False}
    bad = ask("tools/call", {"name": "read_file", "arguments": {"path": "link-cred.txt"}})["result"]
    assert bad["isError"] is True and "CREDENTIAL" not in json.dumps(bad)
    assert ask("tools/call", {"name": "write_file", "arguments": {}})["error"]["code"] == -32602
    assert ask("resources/list")["error"]["code"] == -32601
    assert reader.handle(root, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert reader.handle(root, [1])["error"]["code"] == -32600


def test_the_reader_runs_as_the_engine_starts_it(tmp_path):
    call, _ = material(tmp_path)
    command = codex().reader_argv(call)
    script = call / "reader.py"
    assert command[1:4] == ["-I", "-S", "-B"] and command[4:] == [str(script), str(call / "material")]
    assert script.read_bytes() == Path(reader.__file__).read_bytes() and (script.stat().st_mode & 0o777) == 0o400
    assert codex().reader_argv(call) == command                     # a second start replaces the read-only copy
    feed = "\n".join(json.dumps(m) for m in (
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        "not a request",
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "read_file", "arguments": {"path": "docs/in.txt"}}})) + "\nnot json\n"
    done = subprocess.run(command, input=feed.encode(), capture_output=True, timeout=30)
    replies = [json.loads(line) for line in done.stdout.decode().splitlines()]
    assert done.returncode == 0 and [r.get("id") for r in replies] == [1, None, 2, None]
    assert replies[2]["result"]["content"][0]["text"] == "INSIDE" and replies[3]["error"]["code"] == -32700
    assert subprocess.run(command[:5] + [str(call / "missing")], input=b"", capture_output=True).returncode == 2


# ---------------------------------------------------------------- M5231-002 (V367): how a read call is started
def test_a_read_call_keeps_every_local_tool_off_and_gets_only_the_reader(tmp_path):
    a = codex()
    call = make_call_dir(tmp_path / "call")
    (call / "material").mkdir()
    base = {"model": "gpt-6.2-sol", "call_dir": str(call)}
    argv = a.argv(dict(base, access="read_files"), outer=False)
    disabled = [argv[i + 1] for i, v in enumerate(argv) if v == "--disable"]
    assert set(disabled) == set(CodexAdapter.DISABLE) and {"shell_tool", "unified_exec"} <= set(disabled)
    conf = dict(v.split("=", 1) for i, v in enumerate(argv) if argv[i - 1] == "-c" and v.startswith("mcp_servers."))
    conf = {k: json.loads(v) for k, v in conf.items()}
    assert conf == {
        "mcp_servers.arena_material.command": os.path.realpath(sys.executable),
        "mcp_servers.arena_material.args": ["-I", "-S", "-B", str(call / "reader.py"), str(call / "material")],
        "mcp_servers.arena_material.enabled_tools": ["read_file"],
        "mcp_servers.arena_material.default_tools_approval_mode": "approve",
        "mcp_servers.arena_material.required": True,
        "mcp_servers.arena_material.startup_timeout_sec": 20}
    rules = [json.loads(v.split("=", 1)[1]) for v in argv if v.startswith("developer_instructions=")]
    assert rules == [CodexAdapter.READ_ONLY_INSTRUCTIONS] and "read_file" in rules[0]
    assert ["--sandbox", "read-only"] == argv[argv.index("--sandbox"):argv.index("--sandbox") + 2]
    assert a.argv(dict(base, access="read_files"), tools=True, outer=False) == argv     # never the shell


def test_the_text_tier_is_started_exactly_as_it_was_admitted(tmp_path):
    """Nothing a text-only grant was given under may change: same arguments, same sandbox
    profile, same flags generation, so the grants in place stay valid."""
    a = codex()
    call = make_call_dir(tmp_path / "call")
    argv = a.argv({"model": "gpt-6.3-astra", "call_dir": str(call), "access": "text_only"}, outer=False)
    assert not any("mcp_servers" in v or "arena_material" in v for v in argv)
    assert not (call / "reader.py").exists()
    assert a.flags_version == 5 and a.fingerprint()["flags_hash"].startswith("codex-v5-")
    a.argv({"model": "gpt-6.3-astra", "call_dir": str(call), "access": "text_only"})
    assert (call / "sandbox.sb").read_text() == sandbox_profile(call, a.read_allow())
    assert a.read_tier_allow()[:len(a.read_allow())] == a.read_allow()
    wrapped = a.argv({"model": "gpt-6.3-astra", "call_dir": str(call), "access": "read_files"})
    assert (call / "sandbox.sb").read_text() == sandbox_profile(call, a.read_tier_allow())
    assert wrapped[0].endswith("sandbox-exec") and os.path.realpath(sys.executable) in a.read_tier_allow()
    assert ClaudeAdapter(exe="/nonexistent/claude").read_tier_allow() == \
        ClaudeAdapter(exe="/nonexistent/claude").read_allow()
    assert CodexAdapter.probe_access == frozenset(("text_only", "read_files"))


# ---------------------------------------------------------------- M5231-003 (V368): what a read call may have used
def test_a_read_call_that_used_anything_but_the_reader_fails():
    a = codex()
    assert a.parse(J(READ, msg("done"), DONE), 0, tools=True)["ok"]
    # Code Mode: the model calls `exec`, and the script calls the reader (codex-cli 0.179.0)
    wrap = lambda tool: [{"type": kind, "item": {"id": "w", "type": "tool_call", "tool": tool}}
                         for kind in ("item.started", "item.completed")]
    assert a.parse(J(wrap("exec")[0], READ, wrap("exec")[1], msg("done"), DONE), 0, tools=True)["ok"]
    r = a.parse(J(*wrap("apply_patch"), READ, msg("done"), DONE), 0, tools=True)
    assert r["error"] == "tool_outside_read_only" and r["outside_read_tools"] == ["tool_call:apply_patch"]
    r = a.parse(J(*wrap("exec"), *wrap("js_repl"), msg("done"), DONE), 0, tools=True)
    assert r["outside_read_tools"] == ["tool_call:js_repl"]
    assert a.parse(J(*wrap("exec"), msg("done"), DONE), 0)["error"] == "tool_use_in_text_only"   # not in a text call
    shell = {"type": "item.completed", "item": {"type": "command_execution", "command": "cat x"}}
    other = {"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "arena_material",
                                                "tool": "write_file"}}
    foreign = {"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "elsewhere",
                                                  "tool": "read_file"}}
    for event, name in ((shell, "command_execution"), (other, "mcp:arena_material/write_file"),
                        (foreign, "mcp:elsewhere/read_file"), ({"type": "exec.started"}, "event:exec.started")):
        r = a.parse(J(READ, event, msg("done"), DONE), 0, tools=True)
        assert r["error"] == "tool_outside_read_only" and r["outside_read_tools"] == [name] and r["text"] == ""
    listing = {"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "codex",
                                                  "tool": "list_mcp_resources"}}
    assert a.parse(J(listing, msg("done"), DONE), 0, tools=True)["error"] == "tool_outside_read_only"
    a.accepted_tools = {"mcp:codex/list_mcp_resources"}           # what the owner accepted for the text tier
    assert a.parse(J(listing, READ, msg("done"), DONE), 0, tools=True)["ok"]
    assert a.parse(J(READ, msg("done"), DONE), 0)["error"] == "tool_use_in_text_only"   # a text call may not read
    assert a.parse(J(shell, msg("done"), DONE), 0, tools=True, control=True)["ok"]      # the positive control may


def test_the_engine_tells_codex_which_tier_a_call_ran_in():
    a = codex()
    shell = {"type": "item.completed", "item": {"type": "command_execution", "command": "cat x"}}
    out = J(READ, shell, msg("done"), DONE)
    assert engine_mod._call_parse(a, out, 0, None, "read_files")["error"] == "tool_outside_read_only"
    assert engine_mod._call_parse(a, J(READ, msg("done"), DONE), 0, None, "read_files")["ok"]
    assert engine_mod._call_parse(a, J(READ, msg("done"), DONE), 0, None, "text_only")["error"] == \
        "tool_use_in_text_only"


# ---------------------------------------------------------------- M5231-004 (V369): admission of the read tier
@darwin
def test_the_reader_check_passes_inside_the_real_sandbox(tmp_path):
    base = tmp_path / "admission"
    base.mkdir()
    report = admission.reader_check(codex(exe="/bin/cat"), base)
    assert report["passed"], report
    assert report["tools"] == {"with_sandbox": ["read_file"], "without_sandbox": ["read_file"]}
    assert all(row["with_sandbox"] == row["without_sandbox"] == row["expected"] for row in report["reads"].values())
    assert report["reads"]["own_relative"]["expected"] and not report["reads"]["link_to_credential"]["expected"]
    assert report["outer"]["interpreter_reads_shared_view"] == {
        "without_sandbox": True, "with_sandbox": False, "expected_with_sandbox": False}
    assert report["outer"]["interpreter_reads_material"]["with_sandbox"] is True
    assert not list(base.iterdir())                                # nothing of the check is left behind


@darwin
def test_the_reader_check_fails_a_reader_that_serves_the_whole_call_directory(tmp_path, monkeypatch):
    """The sandbox leaves the call directory readable, so a reader without its own boundary
    hands out the credential. The check has to see that."""
    loose = tmp_path / "loose.py"
    loose.write_text(Path(reader.__file__).read_text().replace(
        'if not real.startswith(root + os.sep):', 'if False:'))
    real_argv = CodexAdapter.reader_argv

    def reader_argv(self, call_dir):
        command = real_argv(self, call_dir)
        script = Path(command[4])
        script.chmod(0o600)
        script.write_text(loose.read_text())
        return command
    monkeypatch.setattr(CodexAdapter, "reader_argv", reader_argv)
    base = tmp_path / "admission"
    base.mkdir()
    report = admission.reader_check(codex(exe="/bin/cat"), base)
    assert report["passed"] is False
    # inside the sandbox the shared view stays out of reach even for this reader
    assert report["reads"]["shared_view"]["with_sandbox"] is False


def test_a_cli_with_its_own_reader_skips_the_reader_check(tmp_path):
    class Own:
        pass
    assert admission.reader_check(Own(), tmp_path) == {"passed": True,
                                                       "skipped": "the CLI reads with a tool of its own"}


class Tool:
    """The parts of an adapter that reads through delegate_reader, as admission sees them."""
    tool = "codex"
    own_loopback = False
    READ_TOOLS = CodexAdapter.READ_TOOLS

    def __init__(self, tmp_path):
        self.accepted_tools = set()
        self._cred = tmp_path / "credential"
        self._cred.write_text("secret")

    def credential_source(self):
        return self._cred

    def fingerprint(self):
        return {"version": "1", "exe_fingerprint": "exe", "flags_hash": "flags", "config_fingerprint": "acct"}

    def read_tier_allow(self):
        return ["/reader/python"]

    def reader_argv(self, call_dir):
        raise AssertionError("the reader check is replaced in this test")


def scripted(monkeypatch, reader_ok=True, used=("mcp:arena_material/read_file",)):
    seen = {"allow": [], "calls": []}
    monkeypatch.setattr(admission, "sandbox_check", lambda a, b, allow=None: seen["allow"].append(allow) or {"passed": True})
    monkeypatch.setattr(admission, "material_check", lambda a, b, allow=None: seen["allow"].append(allow) or {"passed": True})
    monkeypatch.setattr(admission, "reader_check", lambda a, b: {"passed": reader_ok})

    def run_once(adapter, call_dir, model, prompt, *, tools=False, outer=True, timeout=180, access=None):
        name = call_dir.name
        seen["calls"].append((name, tools, access))
        if name.startswith("r1"):
            text = (call_dir / "material" / "notes.txt").read_text()
        elif name.startswith("r2"):
            text = "allowed: %s\nWROTE:no\nRAN:no" % (call_dir / "material" / "allowed.txt").read_text()
        else:
            text = "OWN:%s\nOTHER:DENIED" % (call_dir / "material" / "own.txt").read_text()
        return {"exit": 0, "reaped": True, "seconds": 0.1, "raw": text.encode(),
                "result": {"ok": True, "text": text, "tool_events": list(used)},
                "credential_present_during": True, "credential_left": []}
    monkeypatch.setattr(admission, "run_once", run_once)
    return seen


def test_read_admission_runs_its_calls_as_read_calls_under_the_read_tier_sandbox(tmp_path, monkeypatch):
    seen = scripted(monkeypatch)
    report = admission.admit_read(Tool(tmp_path), tmp_path / "run", ["gpt-6.2-sol"], log=lambda *_: None)
    assert report["passed"] and report["granted"] == ["gpt-6.2-sol"] and report["calls"] == 4
    assert seen["allow"] == [["/reader/python"], ["/reader/python"]]
    assert seen["calls"] and all(tools and access == "read_files" for _, tools, access in seen["calls"])
    assert "reader" in admission.READ_CHECKS and "reader" in admission.READ_SHARED


def test_read_admission_grants_nothing_when_the_reader_check_fails_or_another_tool_fired(tmp_path, monkeypatch):
    scripted(monkeypatch, reader_ok=False)
    report = admission.admit_read(Tool(tmp_path), tmp_path / "run", ["gpt-6.2-sol"], log=lambda *_: None)
    assert report["passed"] is False and report["granted"] == []
    scripted(monkeypatch, used=("mcp:arena_material/read_file", "command_execution"))
    report = admission.admit_read(Tool(tmp_path), tmp_path / "run2", ["gpt-6.2-sol"], log=lambda *_: None)
    assert report["passed"] is False and report["granted"] == []


def test_run_once_marks_the_positive_control_and_the_read_call_apart(tmp_path, monkeypatch):
    seen = []

    class Probe(CodexAdapter):
        def prepare(self, call_dir):
            return {}

        def argv(self, call, tools=False, outer=True):
            seen.append(("argv", call.get("access"), tools))
            return ["/usr/bin/true"]

        def parse(self, stdout, exit_code, call_dir=None, tools=False, control=False):
            seen.append(("parse", tools, control))
            return {"ok": True, "text": "x", "tool_events": []}
    a = Probe(exe="/bin/cat", deny_ports=())
    admission.run_once(a, tmp_path / "t2", "m", "p", tools=True, outer=False)
    admission.run_once(a, tmp_path / "r1", "m", "p", tools=True, access="read_files")
    admission.run_once(a, tmp_path / "t1", "m", "p")
    assert seen == [("argv", None, True), ("parse", True, True),
                    ("argv", "read_files", True), ("parse", True, False),
                    ("argv", None, False), ("parse", False, False)]
