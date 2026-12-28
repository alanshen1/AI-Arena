"""v5.18.9: admissions recorded under the file-bound key follow the same file to its login key
(D56, V326-V328). Offline only. No real credentials and no real CLI.
"""
import pytest

from delegate import delegate_admission as admission
from delegate.delegate_adapters import AntigravityAdapter, CliAdapter, CodexAdapter
from delegate.tests.helpers import make
from delegate.tests.test_v5188 import MODEL, write_login

OTHER = "gemini-4-carbon"
ROWS = ("SELECT version, config_fingerprint, access, model_scope_hash, method, state, verified_at, evidence_ref "
        "FROM delegate_capabilities WHERE tool='antigravity' ORDER BY config_fingerprint, model_scope_hash")


@pytest.fixture
def env(tmp_path, monkeypatch):
    adapter = AntigravityAdapter(exe="/nonexistent/agy")
    version = ["agy-1"]
    monkeypatch.setattr(adapter, "version", lambda: version[0])
    token = tmp_path / AntigravityAdapter.TOKEN
    monkeypatch.setattr(adapter, "credential_source", lambda: str(token))
    write_login(token)
    e = make()
    e.adapters["antigravity"] = adapter
    e.restart()

    def old_grant(granted=(MODEL,), failed=(OTHER,), access="text_only"):
        """Record an admission the way the service did before v5.18.8: under the file-bound key."""
        with monkeypatch.context() as m:
            m.setattr(AntigravityAdapter, "account_fingerprint", CliAdapter.account_fingerprint)
            adapter._fp = None
            fp = adapter.fingerprint()
            assert fp["config_fingerprint"].startswith("antigravity:cred-")
            report = {"models": {name: {} for name in granted + failed}, "granted": list(granted),
                      "fingerprint_frozen": fp}
            admission.grant(e.app.store, adapter, report, "admission/old.json", clock=lambda: 1000.0, access=access)
        adapter._fp = None
        return fp["config_fingerprint"]

    def rows():
        return [tuple(r) for r in e.app.store.conn.execute(ROWS)]

    def usable(model=MODEL, access="text_only"):
        e.app.engine.refresh_fingerprints()
        return e.app.engine.has_access(adapter, access, model)

    try:
        yield e, adapter, token, version, old_grant, rows, usable
    finally:
        e.close()


def test_v326_an_admission_under_the_file_key_follows_the_same_file(env):
    e, adapter, token, version, old_grant, rows, usable = env
    legacy = old_grant()
    old_grant(granted=(MODEL,), failed=(), access="read_files")
    before = rows()
    assert len(before) == 3 and not usable()

    e.restart()
    login = adapter.fingerprint()["config_fingerprint"]
    assert login.startswith("antigravity:login-v1-")
    assert usable() and usable(access="read_files") and not usable(OTHER)
    after = rows()
    assert [r for r in after if r[1] == legacy] == before          # the old rows are left as they were
    carried = [r for r in after if r[1] == login]
    assert [r[:1] + r[2:] for r in carried] == [r[:1] + r[2:] for r in before]   # state, time and evidence kept
    assert len(after) == 6

    e.restart()                                                    # nothing more to carry
    assert rows() == after
    write_login(token, serial="2")                                 # the point of v5.18.8
    e.restart()
    assert usable() and rows() == after


def test_v327_nothing_is_carried_from_another_file_build_or_over_existing_rows(env):
    e, adapter, token, version, old_grant, rows, usable = env
    old_grant()
    write_login(token, serial="2")              # the admitted bytes are gone: no proof left
    e.restart()
    assert not usable() and len(rows()) == 2

    old_grant()                                 # admitted for build agy-1 ...
    version[0] = "agy-2"                        # ... and the CLI updated itself since
    adapter._fp = None
    e.restart()
    assert not usable() and len(rows()) == 4

    version[0] = "agy-1"
    adapter._fp = None
    e.app.store.conn.execute("DELETE FROM delegate_capabilities")
    old_grant()
    report = {"models": {MODEL: {}}, "granted": [], "fingerprint_frozen": adapter.fingerprint()}
    admission.grant(e.app.store, adapter, report, "admission/new.json")     # the login key failed on its own
    e.restart()
    assert not usable() and len(rows()) == 3

    e.app.store.conn.execute("DELETE FROM delegate_capabilities")
    old_grant()
    e.app.store.conn.execute("UPDATE delegate_capabilities SET state='stale' WHERE state='verified'")
    e.restart()
    assert not usable()                         # a revocation is carried as a revocation
    assert sorted(r[5] for r in rows()) == ["failed", "failed", "stale", "stale"]


def test_v328_only_a_login_bound_key_has_a_file_bound_twin(env, tmp_path, monkeypatch):
    e, adapter, token, version, old_grant, rows, usable = env
    pair = adapter.account_rekey()
    assert pair == (adapter.fingerprint()["config_fingerprint"], old_grant())
    assert admission.carry_over(e.app.store.conn, adapter) == 2
    assert admission.carry_over(e.app.store.conn, adapter) == 0
    assert usable()
    token.write_text('{"auth_method": "consumer"}')
    assert adapter.account_rekey() is None      # already file-bound: nothing to move
    assert admission.carry_over(e.app.store.conn, adapter) == 0
    token.unlink()
    assert adapter.account_rekey() is None
    assert CliAdapter.account_rekey(adapter) is None
    assert CodexAdapter(exe="/nonexistent/codex").account_rekey() is None    # Codex was re-admitted, not moved
