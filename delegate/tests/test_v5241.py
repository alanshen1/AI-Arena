"""v5.24.1: the settings page also offers the terminal command for the read tier (M5241-001)."""
import shlex

from delegate import delegate_policy as policy
from delegate.delegate_adapters import AntigravityAdapter, CodexAdapter
from delegate.delegate_runner import FakeAdapter
from delegate.delegate_server import App


def codex():
    a = CodexAdapter(exe="/nonexistent/codex")
    a.version = lambda: "test"
    return a


# ---------------------------------------------------------------- M5241-001 (V371)
def test_the_read_tier_command_names_the_subagent_models_and_leaves_the_accepted_list_alone(tmp_path):
    app = App(tmp_path / "Application Support", 0)
    team = app.config.get()["roles"]
    subs = [path for path, _ in policy.iter_roles(team) if path.startswith("Subagents")]
    assert len(subs) >= 2
    for i, (path, role) in enumerate(p for p in policy.iter_roles(team) if p[0].startswith("Subagents")):
        role.update(tool="codex", model="gpt-6.2-sol" if i else "gpt-6.3-astra")
    team["Synthesizer"] = dict(team["Synthesizer"], tool="codex", model="only-text")
    a = codex()
    a.accepted_tools = {"mcp:codex/list_mcp_resources"}
    read = shlex.split(app._admission_command(a, team, "read_files"))
    assert read[read.index("--data-root") + 1] == str(app.root.path)
    assert read[read.index("--models") + 1] == "gpt-6.2-sol,gpt-6.3-astra"       # not the Synthesizer's model
    assert read[-2:] == ["--access", "read_files"] and "--accept-tools" not in read and "-B" in read
    text = shlex.split(app._admission_command(a, team))
    assert "only-text" in text[text.index("--models") + 1].split(",") and "--access" not in text
    assert text[-2:] == ["--accept-tools", "mcp:codex/list_mcp_resources"]       # the text command is unchanged


def test_no_read_tier_command_without_a_read_tier_or_a_subagent_slot(tmp_path):
    app = App(tmp_path / "Application Support", 0)
    team = app.config.get()["roles"]
    for path, role in policy.iter_roles(team):
        role.update(tool="antigravity" if path.startswith("Subagents") else "codex", model="m")
    assert app._admission_command(codex(), team, "read_files") is None           # codex only plans and writes up
    assert app._admission_command(codex(), team) is not None
    agy = AntigravityAdapter(exe="/nonexistent/agy")
    assert "read_files" not in agy.probe_access
    assert app._admission_command(agy, team, "read_files") is None               # declares no read tier
    assert app._admission_command(FakeAdapter("codex", ["true"]), team, "read_files") is None   # probed from the page
