"""v5.18.8: Antigravity admission follows the login across token rotation (D55, V323-V325).

Offline only. No real credentials and no real CLI.
"""
import json

import pytest

from delegate import delegate_admission as admission
from delegate.delegate_adapters import AntigravityAdapter
from delegate.tests.helpers import make

MODEL = "gemini-4-neon-high"


def write_login(path, email="alice@example.test", method="consumer", serial="1", **extra):
    # A refresh may replace the whole file: new tokens, new expiry, new writer id, new inode.
    data = {"token": {"access_token": "access-" + serial, "token_type": "Bearer",
                      "refresh_token": "refresh-" + serial, "expiry": "2026-12-22T00:00:0%s" % serial,
                      "expires_in": 3599},
            "auth_method": method, "id_token_email": email, "writer_id": "writer-" + serial}
    data.update(extra)
    new = path.with_suffix(".new")
    new.write_text(json.dumps(data))
    new.replace(path)


@pytest.fixture
def agy(tmp_path, monkeypatch):
    adapter = AntigravityAdapter(exe="/nonexistent/agy")
    monkeypatch.setattr(adapter, "version", lambda: "agy-test")
    token = tmp_path / AntigravityAdapter.TOKEN
    monkeypatch.setattr(adapter, "credential_source", lambda: str(token))
    write_login(token)
    return adapter, token


def test_v323_refresh_keeps_the_fingerprint_and_another_login_changes_it(agy):
    adapter, token = agy
    original = adapter.fingerprint()
    assert original["config_fingerprint"].startswith("antigravity:login-v1-")
    assert all(s not in str(original) for s in ("alice", "example.test", "access-1", "refresh-1", "writer-1"))
    write_login(token, serial="2")
    assert adapter.fingerprint() == original
    write_login(token, email="bob@example.test")
    assert adapter.fingerprint() != original
    write_login(token, method="enterprise")
    assert adapter.fingerprint() != original
    write_login(token, serial="3")
    assert adapter.fingerprint() == original
    assert not adapter.has_stable_account_id          # D26 unchanged: the e-mail is not an immutable id


def test_v324_refresh_keeps_the_grant_without_restoring_a_revocation(agy):
    adapter, token = agy
    e = make()
    try:
        e.adapters["antigravity"] = adapter
        e.restart()
        engine = e.app.engine
        report = {"models": {MODEL: {}}, "granted": [MODEL], "fingerprint_frozen": adapter.fingerprint()}
        admission.grant(e.app.store, adapter, report, "test")
        engine.refresh_fingerprints()
        assert engine.has_access(adapter, "text_only", MODEL)
        assert not engine.has_access(adapter, "text_only", "other")

        write_login(token, serial="2")
        engine.refresh_fingerprints()
        assert engine._fingerprint(adapter) == report["fingerprint_frozen"]
        assert engine.has_access(adapter, "text_only", MODEL)

        write_login(token, email="bob@example.test")
        engine.refresh_fingerprints()
        assert not engine.has_access(adapter, "text_only", MODEL)
        with pytest.raises(admission.AdmissionChanged):
            admission.grant(e.app.store, adapter, report, "late")

        write_login(token, serial="3")
        engine.refresh_fingerprints()
        assert engine.has_access(adapter, "text_only", MODEL)
        engine.mark_capability_stale("antigravity", "text_only", MODEL)
        write_login(token, serial="4")
        engine.refresh_fingerprints()
        assert not engine.has_access(adapter, "text_only", MODEL)
    finally:
        e.close()


def test_v325_missing_or_ambiguous_identity_stays_bound_to_the_file(agy):
    adapter, token = agy
    original = adapter.fingerprint()
    valid = json.loads(token.read_text())
    cases = (
        dict(valid, id_token_email=""), dict(valid, id_token_email="   "), dict(valid, id_token_email=None),
        dict(valid, id_token_email=["alice@example.test"]),
        dict(valid, auth_method=""), dict(valid, auth_method=None),
        {k: v for k, v in valid.items() if k != "id_token_email"},
        {k: v for k, v in valid.items() if k != "auth_method"},
        dict(valid, token=None), dict(valid, token={}),
        dict(valid, token=dict(valid["token"], refresh_token="", access_token="")),
    )
    seen = set()
    for data in cases:
        token.write_text(json.dumps(data))
        fp = adapter.fingerprint()["config_fingerprint"]
        assert fp.startswith("antigravity:cred-"), data
        seen.add(fp)
    assert len(seen) == len(cases)                    # the fallback still follows the file's bytes
    for raw in ("not json", "[]", '"alice@example.test"'):
        token.write_text(raw)
        assert adapter.fingerprint()["config_fingerprint"].startswith("antigravity:cred-")
    token.unlink()
    assert adapter.fingerprint()["config_fingerprint"] == "antigravity:account-unresolved"
    write_login(token, serial="9")
    assert adapter.fingerprint() == original
