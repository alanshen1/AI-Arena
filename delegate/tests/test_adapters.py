"""Real adapters, offline: output parsing, the text-only tool rule, the sandbox
profile and the text read path. No model is called here.
"""
import json
import subprocess
import sys

import pytest

from delegate.delegate_adapters import AntigravityAdapter, CodexAdapter
from delegate.delegate_runner import sandbox_profile, sandboxed
from delegate.tests.helpers import make

J = lambda *events: "\n".join(json.dumps(e) for e in events).encode()


def codex():
    a = CodexAdapter(exe="/nonexistent/codex")
    a.version = lambda: "test"
    return a


def msg(text, phase="final_answer"):
    return {"type": "item.completed", "item": {"id": "i", "type": "agent_message", "phase": phase, "text": text}}


DONE = {"type": "turn.completed", "usage": {}}


def test_codex_takes_only_the_final_answer():
    out = J({"type": "thread.started"}, msg("thinking out loud", "commentary"), msg("FINAL"), DONE)
    r = codex().parse(out, 0)
    assert r["ok"] and r["text"] == "FINAL" and r["actual_model"] is None       # exec carries no model field
    assert codex().parse(J(msg("only progress", "commentary"), DONE), 0)["error"] == "empty_output"
    assert codex().parse(J(msg("FINAL")), 0)["error"] == "protocol_incomplete"   # no turn.completed
    assert codex().parse(out, 1)["error"] == "tool_error"
    assert codex().parse(b"not json at all\n" + out, 0)["ok"]                     # stray log lines are ignored


def test_codex_usage_limit_is_reported_as_quota_exhausted():
    text = "You\u2019ve hit your usage limit. Upgrade to Pro or try again at 11:27 PM."
    out = J({"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"},
            {"type": "error", "message": text}, {"type": "turn.failed", "error": {"message": text}})
    assert codex().parse(out, 1)["error"] == "quota_exhausted"
    assert codex().parse(J({"type": "turn.failed", "error": {"message": "boom"}}), 1)["error"] == "tool_error"


def test_codex_tool_event_fails_a_text_only_call_unless_accepted():
    call = {"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "codex",
                                               "tool": "list_mcp_resources", "status": "completed"}}
    out = J(call, msg("DENIED"), DONE)
    a = codex()
    r = a.parse(out, 0)
    assert not r["ok"] and r["error"] == "tool_use_in_text_only"
    assert r["tool_events"] == ["mcp:codex/list_mcp_resources"]
    assert a.parse(out, 0, tools=True, control=True)["ok"]      # the positive control is allowed to use tools
    assert a.parse(out, 0, tools=True)["error"] == "tool_outside_read_only"     # v5.23.1: a read call is not
    a.accepted_tools = {"mcp:codex/list_mcp_resources"}
    assert a.parse(out, 0)["ok"]
    shell = {"type": "item.completed", "item": {"type": "command_execution", "command": "cat x"}}
    assert a.parse(J(shell, msg("x"), DONE), 0)["error"] == "tool_use_in_text_only"


def test_codex_text_only_applies_to_admission_and_real_calls_but_not_positive_control(tmp_path):
    a = codex()
    call = {"model": "gpt-6.3-astra", "call_dir": str(tmp_path)}
    probe = a.argv(call, outer=False)
    live = a.argv(dict(call, access="text_only"), outer=False)
    control = a.argv(call, tools=True, outer=False)
    assert probe == live
    overrides = [v for v in live if v.startswith("developer_instructions=")]
    assert len(overrides) == 1
    rule = json.loads(overrides[0].split("=", 1)[1])
    assert "Do not call any tools" in rule and "exec" in rule
    assert live[live.index(overrides[0]) - 1] == "-c"
    assert not any(v.startswith("developer_instructions=") for v in control)
    assert "shell_tool" in live and "shell_tool" not in control
    assert live[live.index("-m") + 1] == "gpt-6.3-astra"
    assert a.fingerprint()["flags_hash"].startswith("codex-v5-")


def test_codex_exec_around_accepted_mcp_calls_still_fails_text_only():
    # 0.179.0 emits an outer exec pair even when the nested MCP event is accepted.
    a = codex()
    a.accepted_tools = {"mcp:codex/list_mcp_resources", "mcp:codex/list_mcp_resource_templates"}
    wrapper = {"id": "item_1", "type": "tool_call", "tool": "exec"}
    nested = {"type": "item.completed", "item": {"id": "item_2", "type": "mcp_tool_call",
                                                "server": "codex", "tool": "list_mcp_resources"}}
    assert a.parse(J(nested, msg("DENIED"), DONE), 0)["ok"]
    out = J({"type": "item.started", "item": wrapper}, nested,
            {"type": "item.completed", "item": wrapper}, msg("DENIED"), DONE)
    result = a.parse(out, 0)
    assert not result["ok"] and result["error"] == "tool_use_in_text_only"
    assert a.tool_violation(result["tool_events"])


def agy(deny=("view_file", "run_command")):
    a = AntigravityAdapter(exe="/nonexistent/agy", deny_tools=deny)
    a.version = lambda: "test"
    return a


def agy_out(tools, steps=(), status="SUCCESS", text="OK\n"):
    events = [{"event": "init", "init": {"model": "gemini-4-hydrogen-low", "tools": list(tools)}}]
    events += [{"event": "step_update", "step_update": s} for s in steps]
    events.append({"event": "result", "result": {"status": status, "response": text}})
    return J(*events)


def test_antigravity_reports_the_actual_model_and_guards_the_tool_list():
    r = agy().parse(agy_out(["view_file", "run_command", "finish"]), 0)
    assert r["ok"] and r["text"] == "OK" and r["actual_model"] == "gemini-4-hydrogen-low"
    # user_input step_update echoes the prompt and is not a tool call
    r = agy().parse(agy_out(["view_file", "run_command", "finish"], [{"step_type": "user_input"}]), 0)
    assert r["ok"] and r["tool_events"] == []
    r = agy().parse(agy_out(["view_file", "run_command", "finish", "brand_new_tool"]), 0)
    assert r["error"] == "tool_scope_changed" and r["undenied_tools"] == ["brand_new_tool"]
    used = [{"step_type": "tool", "state": "DONE", "tool_name": "read_file"}]
    r = agy().parse(agy_out(["view_file", "run_command", "finish"], used), 0)
    assert r["error"] == "tool_use_in_text_only" and r["tool_events"] == ["read_file"]
    # A tool attempt blocked by permissions.deny (ACTIVE -> ERROR) is not an execution
    denied_steps = [
        {"step_index": 2, "step_type": "tool", "state": "ACTIVE", "tool_name": "read_file"},
        {"step_index": 2, "step_type": "tool", "state": "ERROR", "tool_name": "read_file",
         "tool_info": {"name": "read_file", "error": {
             "type": "TOOL_ERROR",
             "message": "permission check failed for read_file: Permission denied for read_file(x). Matches user-configured deny rule."}}},
    ]
    r = agy().parse(agy_out(["view_file", "run_command", "finish"], denied_steps, text="DENIED\n"), 0)
    assert r["ok"] and r["text"] == "DENIED" and r["tool_events"] == []
    # A non-permission tool error still fails closed
    other_err = [
        {"step_index": 2, "step_type": "tool", "state": "ACTIVE", "tool_name": "run_command"},
        {"step_index": 2, "step_type": "tool", "state": "ERROR", "tool_name": "run_command",
         "tool_info": {"name": "run_command", "error": {"type": "TOOL_ERROR", "message": "exit code 1"}}},
    ]
    r = agy().parse(agy_out(["view_file", "run_command", "finish"], other_err), 0)
    assert r["error"] == "tool_use_in_text_only" and r["tool_events"] == ["run_command"]
    assert agy().parse(agy_out(["view_file", "finish"], status="ERROR"), 0)["error"] == "tool_error"
    assert agy().parse(agy_out(["finish"], text=""), 0)["error"] == "empty_output"
    assert agy().parse(b"", 0)["error"] == "protocol_incomplete"


def test_antigravity_never_adds_effort_to_a_model_id():
    argv = agy().argv({"model": "gemini-4-neon-high", "call_dir": "/tmp/x-not-created", "prompt": "hi"}, outer=False)
    assert "--effort" not in argv and argv[argv.index("--model") + 1] == "gemini-4-neon-high"
    assert "--no-server" in argv and "--disable-slash-commands" in argv
    assert json.loads(argv[argv.index("--settings") + 1]) == {
        "permissions": {"deny": list(AntigravityAdapter.DENY_PERMISSION_RULES)}
    }


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Keychain isolation test")
def test_antigravity_prepare_creates_and_cleans_isolated_keychain(tmp_path):
    cred = tmp_path / "antigravity-oauth-token"
    cred.write_text('{"access_token": "tok-123456789012345678901234"}')
    a = agy()
    a.credential_source = lambda: str(cred)
    call_dir = tmp_path / "call"
    for sub in ("home", "tmp", "work"):
        (call_dir / sub).mkdir(parents=True)
    a.prepare(call_dir)
    kc = call_dir / "home" / "Library" / "Keychains" / "login.keychain-db"
    assert kc.is_file()
    a.cleanup(call_dir)
    assert not (call_dir / "home").exists()


def test_codex_argv_disables_every_listed_tool_and_isolates_config():
    argv = codex().argv({"model": "default", "effort": "default", "call_dir": "/tmp/x-not-created"}, outer=False)
    disabled = [argv[i + 1] for i, a in enumerate(argv) if a == "--disable"]
    assert set(CodexAdapter.DISABLE) == set(disabled) and "shell_tool" in disabled
    for flag in ("--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check"):
        assert flag in argv
    assert argv[argv.index("--sandbox") + 1] == "read-only" and argv[-1] == "-" and "-m" not in argv


@pytest.mark.skipif(sys.platform != "darwin", reason="seatbelt profile is macOS only")
def test_sandbox_blocks_reads_writes_and_loopback(tmp_path):
    call = tmp_path / "call"
    (call / "work").mkdir(parents=True)
    (tmp_path / "outside.txt").write_text("x")
    run = lambda cmd, **kw: subprocess.run(sandboxed(call, ["/bin/sh", "-c", cmd], **kw),
                                           capture_output=True, timeout=15).returncode == 0
    assert run("echo ok > %s/work/in.txt && /bin/cat %s/work/in.txt" % (call.resolve(), call.resolve()))
    assert not run("/bin/cat %s" % (tmp_path / "outside.txt").resolve())
    assert not run("echo x > %s" % (tmp_path / "w.txt").resolve())
    assert not run("ls %s" % __import__("pathlib").Path.home())
    profile = sandbox_profile(call, own_loopback=True, deny_ports=[8765, 8766])
    assert '(deny network-outbound (remote ip "localhost:8766"))' in profile
    assert '(allow network-bind (local tcp "localhost:*"))' in profile
    assert "(deny network-bind)" in sandbox_profile(call)
    # Real sandbox-exec checks with positive control so python actually starts inside Seatbelt (R-01, R-06)
    py_allow = [str(__import__("pathlib").Path(sys.executable).resolve().parents[1])]
    py = "%s -S -I" % sys.executable
    assert run("%s -c 'import socket'" % py, read_allow=py_allow)
    assert not run("%s -c \"import socket; s=socket.socket(); s.bind(('127.0.0.1', 0)); s.close()\"" % py,
                   read_allow=py_allow)
    assert run("%s -c \"import socket; s=socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(1); s.close()\"" % py,
               read_allow=py_allow, own_loopback=True, deny_ports=[18766])
    assert not run("%s -c \"import socket; s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(('0.0.0.0', 0)); s.close()\"" % py,
                   read_allow=py_allow, own_loopback=True, deny_ports=[18766])
    assert not run("%s -c \"import socket; s=socket.socket(); s.bind(('127.0.0.1', 18766)); s.close()\"" % py,
                   read_allow=py_allow, own_loopback=True, deny_ports=[18766])


def test_text_read_mode_sends_file_text_and_needs_only_text_access():
    e = make()
    try:
        for a in e.adapters.values():
            a.verified = frozenset(("text_only",))                      # no read_files anywhere
        assert [u["access"] for u in e.preflight()[1]["unmet"]] == ["read_files"] * 3
        status, pre = e.preflight(read_mode="text")
        assert status == 200 and pre["unmet"] == [] and pre["flows"][1]["forms"] == ["file_text"]
        caps = e.get("/api/delegate/capabilities")[1]
        assert caps["can_create"] is True and caps["read_modes"] == ["text"] and caps["unmet"] == []
        # When an active role lacks text_only, capabilities.unmet lists only text_only blockers (not P1 read_files).
        e.adapters["codex"].verified = frozenset()
        blocked = e.get("/api/delegate/capabilities")[1]
        assert blocked["can_create"] is False and len(blocked["unmet"]) == 1
        assert blocked["unmet"][0]["tool"] == "codex" and blocked["unmet"][0]["access"] == "text_only"
        e.adapters["codex"].verified = frozenset(("text_only",))
        did = e.create(read_mode="text", pattern="routing", call_limit=3)
        e.approve(e.wait(did, ["awaiting_approval"]))
        e.wait(did, ["done"])
        inv = e.app.store.conn.execute(
            "SELECT id FROM delegate_invocations WHERE delegation_id=? AND purpose='execute'", (did,)).fetchone()[0]
        prompt = json.loads((e.tmp / "root" / "runs" / did / "calls" / inv / "prompt.txt").read_text())
        files = {f["path"]: f for f in prompt["materials"]["files"]}
        assert prompt["view"] is None and files["README.md"]["text"] == "# Billing\n"
        assert ".env" not in files and not files["src/billing.py"]["truncated"]
        assert e.preflight(read_mode="everything")[0] == 422
    finally:
        e.close()


# ---------------------------------------------------------------- Claude (offline)
from delegate.delegate_adapters import ClaudeAdapter
from delegate.delegate_runner import Launch, prepare_call_dir


def claude(tmp_path):
    token = tmp_path / "claude.token"
    token.write_text("sk-test-token-0123456789abcdef\n")
    a = ClaudeAdapter(exe="/nonexistent/versions/claude", token_path=token)
    a.version = lambda: "test"
    return a


def claude_out(tools=(), used=(), result="OK", subtype="success", servers=()):
    content = [{"type": "tool_use", "name": n, "input": {}} for n in used] + [{"type": "text", "text": result}]
    return J({"type": "system", "subtype": "init", "model": "claude-opus", "tools": list(tools),
              "mcp_servers": [{"name": s} for s in servers]},
             {"type": "assistant", "message": {"content": content}},
             {"type": "result", "subtype": subtype, "is_error": subtype != "success", "result": result})


def test_claude_parse_and_text_only_rule(tmp_path):
    a = claude(tmp_path)
    r = a.parse(claude_out(), 0)
    assert r["ok"] and r["text"] == "OK" and r["actual_model"] == "claude-opus"
    assert a.parse(claude_out(tools=["Read"]), 0)["error"] == "tool_use_in_text_only"     # a declared tool is enough
    assert a.parse(claude_out(used=["Bash"]), 0)["error"] == "tool_use_in_text_only"
    assert a.parse(claude_out(servers=["user-mcp"]), 0)["error"] == "tool_use_in_text_only"
    assert a.parse(claude_out(tools=["Read"], used=["Read"]), 0, tools=True)["ok"]         # positive control
    assert a.parse(claude_out(subtype="error_max_turns"), 0)["error"] == "tool_error"
    assert a.parse(claude_out(result=""), 0)["error"] == "empty_output"
    assert a.parse(b"", 0)["error"] == "protocol_incomplete"


def test_claude_token_stays_out_of_argv_and_off_disk(tmp_path):
    a = claude(tmp_path)
    call_dir = tmp_path / "call"
    env = a.prepare(call_dir)
    argv = a.argv({"model": "opus", "effort": "default", "call_dir": str(call_dir), "prompt": "hi"}, outer=False)
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-test-token-0123456789abcdef"
    assert not any("sk-test" in part for part in argv)
    assert argv[argv.index("--tools") + 1] == "" and argv[argv.index("--setting-sources") + 1] == ""
    for flag in ("--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands"):
        assert flag in argv
    prepare_call_dir(call_dir, ["/bin/sh", "-c", "printf %s \"$CLAUDE_CODE_OAUTH_TOKEN\" | wc -c"], "", env)
    launch = Launch(call_dir, env)
    launch.start(); launch.go(); launch.wait(10)
    assert launch.stdout().strip() == b"30"                          # the child received it
    on_disk = b"".join(p.read_bytes() for p in call_dir.rglob("*") if p.is_file())
    assert b"sk-test-token" not in on_disk and launch.env == {}      # nothing in the call directory


def test_store_token_is_hidden_and_private(tmp_path, monkeypatch, capsys):
    import getpass
    from delegate import delegate_launcher
    monkeypatch.setattr(getpass, "getpass", lambda prompt: "  sk-ant-oat-abcdefghijklmnopqrstuvwxyz  ")
    assert delegate_launcher.main(["--data-root", str(tmp_path / "root"), "store-token", "claude"]) == 0
    path = tmp_path / "root" / "credentials" / "claude.token"
    assert path.read_text() == "sk-ant-oat-abcdefghijklmnopqrstuvwxyz" and oct(path.stat().st_mode)[-3:] == "600"
    assert "sk-ant" not in capsys.readouterr().out
    monkeypatch.setattr(getpass, "getpass", lambda prompt: "short")
    assert delegate_launcher.main(["--data-root", str(tmp_path / "root"), "store-token", "claude"]) == 1
    assert delegate_launcher.main(["--data-root", str(tmp_path / "root"), "store-token", "codex"]) == 2


def test_a_single_code_fence_around_the_json_is_accepted():
    from delegate import delegate_policy as policy, delegate_prompts as prompts
    body = '{"summary": "ok", "evidence": []}'
    assert prompts.parse_result("```json\n" + body + "\n```")["summary"] == "ok"
    assert prompts.parse_result("```\n" + body + "\n```")["summary"] == "ok"
    assert policy.parse_plan_text('```json\n{"schema_version": 3, "tasks": []}\n```')["schema_version"] == 3
    for bad in ("Here you go:\n```json\n" + body + "\n```", "```json\n" + body + "\n```\n```json\n{}\n```",
                "```python\n" + body + "\n```"):
        with pytest.raises(policy.PolicyError):
            prompts.parse_result(bad)


def test_sandbox_check_works_under_a_long_path_with_spaces(tmp_path):
    """The default data root is ~/Library/Application Support/AI Arena Delegate/."""
    from delegate.delegate_admission import sandbox_check
    base = tmp_path / "Application Support" / ("AI Arena Delegate " + "x" * 80)
    base.mkdir(parents=True)
    a = CodexAdapter(exe="/bin/cat", deny_ports=())
    a.deny_ports = [1]                       # cannot be bound, so a stand-in port is used
    report = sandbox_check(a, base)
    assert report["passed"], report["checks"]
    assert not (tmp_path / "Application").exists()      # an unquoted redirect would have written here


def test_settings_offer_a_terminal_command_for_admission_only_tools(tmp_path):
    import shlex
    from delegate import delegate_policy as policy
    from delegate.delegate_runner import FakeAdapter
    from delegate.delegate_server import App
    a = codex()
    a.accepted_tools = {"mcp:codex/list_mcp_resources"}
    app = App(tmp_path / "Application Support", 0)
    team = app.config.get()["roles"]
    command = shlex.split(app._admission_command(a, team))
    assert command[command.index("--data-root") + 1] == str(app.root.path)      # spaces survive the shell
    models = {r["model"] for _, r in policy.iter_roles(team) if r["tool"] == "codex"}
    assert set(command[command.index("--models") + 1].split(",")) == models
    assert command[-2:] == ["--accept-tools", "mcp:codex/list_mcp_resources"]   # a rerun keeps the accepted list
    assert app._admission_command(FakeAdapter("codex", ["true"]), team) is None  # probed from the page instead
    unused = dict(team, Synthesizer=dict(team["Synthesizer"], tool="claude"))
    assert app._admission_command(a, unused) is None
