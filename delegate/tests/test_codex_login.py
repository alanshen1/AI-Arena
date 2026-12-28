"""Offline checks for Codex admission across login changes. No real credentials or CLI."""
import base64
import json

import pytest

from delegate import delegate_admission as admission
from delegate.delegate_adapters import CodexAdapter
from delegate.tests.helpers import make


def replace_login(path, account="work", user="alice", serial="1"):
    # Codex replaces the entire file on refresh. Only the account and identity stay the same.
    claims = {"iss": "https://example.test", "sub": user, "jti": serial,
              "https://api.openai.com/auth": {"chatgpt_account_id": account}}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    data = {"auth_mode": "chatgpt", "tokens": {"account_id": account,
            "access_token": "token-" + serial, "id_token": "test." + payload + ".test"}}
    new = path.with_suffix(".new")
    new.write_text(json.dumps(data))
    new.replace(path)


@pytest.fixture
def codex(tmp_path, monkeypatch):
    adapter = CodexAdapter(exe="/nonexistent/codex")
    monkeypatch.setattr(adapter, "version", lambda: "codex-test")
    auth = tmp_path / "auth.json"
    monkeypatch.setattr(adapter, "credential_source", lambda: str(auth))
    replace_login(auth)
    return adapter, auth


def test_refresh_keeps_the_grant_but_switching_login_updates_the_first_capabilities_response(codex):
    adapter, auth = codex
    e = make()
    try:
        e.adapters["codex"] = adapter
        e.restart()
        team = e.roles()
        model = "gpt-6.3-astra"
        team["Synthesizer"].update(tool="claude", model="opus")
        team["Subagents"][1].update(tool="codex", model=model)
        e.app.config.save(team, 0)
        report = {"models": {model: {}}, "granted": [model], "fingerprint_frozen": adapter.fingerprint()}
        admission.grant(e.app.store, adapter, report, "test")

        def check(expected):
            status, caps = e.get("/api/delegate/capabilities")
            assert status == 200 and caps["can_create"] is expected
            assert ("text" in caps["read_modes"]) is expected
            assert (caps["unmet"] == []) is expected
            status, pre = e.preflight(roles=team, read_mode="text")
            assert status == 200 and (pre["unmet"] == []) is expected

        check(True)
        replace_login(auth, serial="2")
        check(True)
        replace_login(auth, account="other")
        check(False)
        with pytest.raises(admission.AdmissionChanged):
            admission.grant(e.app.store, adapter, report, "late")
        replace_login(auth, user="bob")  # same workspace, different person
        check(False)
        replace_login(auth, serial="3")
        check(True)
        auth.unlink()
        check(False)
        assert not e.starts()
    finally:
        e.close()


def test_refresh_does_not_restore_a_revocation_or_cover_another_model(codex):
    adapter, auth = codex
    e = make()
    try:
        e.adapters["codex"] = adapter
        e.restart()
        engine = e.app.engine
        model = "gpt-6.3-astra"
        report = {"models": {model: {}}, "granted": [model], "fingerprint_frozen": adapter.fingerprint()}
        admission.grant(e.app.store, adapter, report, "test")
        engine.refresh_fingerprints()
        assert engine.has_access(adapter, "text_only", model)
        assert not engine.has_access(adapter, "text_only", "other")
        engine.mark_capability_stale("codex", "text_only", model)
        replace_login(auth, serial="2")
        engine.refresh_fingerprints()
        assert engine._fingerprint(adapter) == report["fingerprint_frozen"]
        assert not engine.has_access(adapter, "text_only", model)
    finally:
        e.close()


def test_missing_or_ambiguous_identity_does_not_inherit_a_chatgpt_grant(codex):
    adapter, auth = codex
    original = adapter.fingerprint()
    assert all(s not in str(original) for s in ("alice", "work", "token-1"))
    valid = json.loads(auth.read_text())
    for data in (dict(valid, OPENAI_API_KEY="other"), dict(valid, auth_mode="apikey"),
                 {"tokens": dict(valid["tokens"], id_token="bad")},
                 {"tokens": dict(valid["tokens"], account_id=None)}, {"tokens": None}):
        auth.write_text(json.dumps(data))
        assert adapter.fingerprint() != original
    auth.write_text('{"OPENAI_API_KEY":"key-one"}')
    first = adapter.fingerprint()
    auth.write_text('{"OPENAI_API_KEY":"key-two"}')
    assert adapter.fingerprint() != first
    assert not adapter.has_stable_account_id
