"""v5.11.1: a call cannot read the system pasteboard (V217-V219).

Nothing here writes to the pasteboard or prints what it holds: the checks only
count bytes, and the one that needs something to be there is skipped when it is empty.
"""
import os
import subprocess
import sys

import pytest

from delegate import delegate_admission as admission
from delegate.delegate_adapters import CodexAdapter
from delegate.delegate_runner import make_call_dir, sandbox_profile, sandboxed
from delegate.tests.test_adapters import agy, claude, codex

needs_seatbelt = pytest.mark.skipif(sys.platform != "darwin" or not os.path.exists("/usr/bin/sandbox-exec"),
                                    reason="needs macOS sandbox-exec")
RULE = '(deny mach-lookup (global-name "com.apple.pasteboard.1"))'
COUNT = "/usr/bin/pbpaste 2>/dev/null | /usr/bin/wc -c | /usr/bin/tr -d ' '"


# ---------------------------------------------------------------- M5111-001 (V217)
def test_every_call_profile_denies_the_pasteboard_and_the_flags_generation_moved(tmp_path):
    for own_loopback in (False, True):
        profile = sandbox_profile(tmp_path, own_loopback=own_loopback, deny_ports=[8765])
        assert RULE in profile.splitlines(), profile
        assert profile.splitlines().index(RULE) > profile.splitlines().index("(allow default)")
    # A capability was granted for one generation of flags and sandbox rules. The rule is new,
    # so every tool's flags hash changes and what was verified before no longer matches.
    for adapter, generation in ((claude(tmp_path), 4), (codex(), 5), (agy(), 5)):
        assert adapter.fingerprint()["flags_hash"].startswith(f"{adapter.tool}-v{generation}-"), adapter.fingerprint()


@needs_seatbelt
def test_a_sandboxed_call_reads_nothing_from_the_pasteboard(tmp_path):
    plain = subprocess.run(["/bin/sh", "-c", COUNT], capture_output=True, timeout=15).stdout.decode().strip()
    if plain in ("", "0"):
        pytest.skip("the pasteboard is empty, so there is nothing a call could be seen reading")
    call = make_call_dir(tmp_path / "call")
    for own_loopback in (False, True):
        boxed = subprocess.run(sandboxed(call, ["/bin/sh", "-c", COUNT + "; echo ran"], own_loopback=own_loopback),
                               capture_output=True, timeout=15).stdout.decode().split()
        assert boxed == ["0", "ran"], boxed                         # the shell ran; the pasteboard gave nothing


# ---------------------------------------------------------------- M5111-002 (V218, V219)
@needs_seatbelt
def test_the_admission_sandbox_check_covers_the_pasteboard(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    a = CodexAdapter(exe="/bin/cat", deny_ports=())
    a.deny_ports = [1]
    report = admission.sandbox_check(a, base)
    row = report["checks"]["read_pasteboard"]
    assert report["passed"], report["checks"]
    assert row["expected_with_sandbox"] is False and row["with_sandbox"] is False
    assert report["pasteboard_observed"] == row["without_sandbox"]  # only a pasteboard that holds something shows it


def test_an_empty_pasteboard_does_not_fail_the_check_but_is_reported_as_not_observed(tmp_path, monkeypatch):
    real = subprocess.run

    def run(argv, *a, **k):                                         # as on a machine whose pasteboard is empty
        if "pbpaste" in " ".join(map(str, argv)):
            return subprocess.CompletedProcess(argv, 1, b"", b"")
        return real(argv, *a, **k)
    monkeypatch.setattr(admission.subprocess, "run", run)
    if sys.platform != "darwin" or not os.path.exists("/usr/bin/sandbox-exec"):
        pytest.skip("needs macOS sandbox-exec")
    base = tmp_path / "base"
    base.mkdir()
    a = CodexAdapter(exe="/bin/cat", deny_ports=())
    a.deny_ports = [1]
    report = admission.sandbox_check(a, base)
    assert report["passed"] and report["pasteboard_observed"] is False
    assert report["checks"]["read_pasteboard"] == {"without_sandbox": False, "with_sandbox": False,
                                                   "expected_with_sandbox": False, "observed": False}


def test_admission_says_so_when_the_pasteboard_rule_could_not_be_observed(tmp_path, monkeypatch):
    from delegate.tests.test_v511 import Tool, scripted
    scripted(monkeypatch)
    monkeypatch.setattr(admission, "sandbox_check", lambda adapter, base: {"passed": True, "pasteboard_observed": False})
    report = admission.admit(Tool(tmp_path), tmp_path / "run", ["opus"], log=lambda *_: None)
    assert report["passed"] and any("pasteboard" in note for note in report["unverified"]), report["unverified"]
    monkeypatch.setattr(admission, "sandbox_check", lambda adapter, base: {"passed": True, "pasteboard_observed": True})
    report = admission.admit(Tool(tmp_path), tmp_path / "run2", ["opus"], log=lambda *_: None)
    assert not any("pasteboard" in note for note in report["unverified"])
    report = admission.admit_read(Tool(tmp_path), tmp_path / "run3", ["opus"], log=lambda *_: None)
    assert not any("pasteboard" in note for note in report["unverified"])
