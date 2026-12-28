"""`import-login antigravity`: the user copies the CLI's sign-in out of the macOS keychain once."""
import os
import stat

from delegate import delegate_launcher as L


class Done:
    def __init__(self, code, out=b"", err=b""):
        self.returncode, self.stdout, self.stderr = code, out, err


def test_it_saves_what_the_keychain_returned_privately_and_prints_no_part_of_it(tmp_path, capsys):
    asked = []
    secret = b"go-keyring-base64:QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=\n"
    code = L.import_login(str(tmp_path), "antigravity", run=lambda argv, **kw: asked.append(argv) or Done(0, secret))
    path = tmp_path / "credentials" / "antigravity.login"
    assert code == 0 and path.read_bytes() == secret.strip()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    assert asked == [["/usr/bin/security", "find-generic-password", "-s", "gemini", "-a", "antigravity-unified", "-w"]]
    said = "".join(capsys.readouterr())
    assert "QUJD" not in said and "go-keyring" not in said and str(path) in said


def test_it_saves_nothing_when_the_keychain_has_no_such_entry_or_access_is_refused(tmp_path, capsys):
    for done in (Done(44, b"", b"could not be found"), Done(0, b"  \n"), Done(51, b"", b"User canceled")):
        assert L.import_login(str(tmp_path), "antigravity", run=lambda argv, **kw: done) == 1
    assert not (tmp_path / "credentials" / "antigravity.login").exists()
    assert "agy login" in capsys.readouterr().err


def test_it_knows_no_other_tool(tmp_path):
    assert L.import_login(str(tmp_path), "codex", run=lambda *a, **k: Done(0, b"x" * 40)) == 2


# ---- the adapter side: an imported sign-in goes into the call's own keychain
import base64
import json
import subprocess
import sys

import pytest

from delegate import delegate_runner as R
from delegate.delegate_adapters import AntigravityAdapter

LOGIN = {"token": {"access_token": "a" * 60, "token_type": "Bearer", "refresh_token": "r" * 60,
                   "expiry": "2026-12-25T14:08:58+09:00"},
         "auth_method": "consumer", "unified": True, "id_token_email": "someone@example.com", "writer_id": "w" * 43}


def exported(tmp_path, login=LOGIN):
    path = tmp_path / "credentials" / "antigravity.login"
    path.parent.mkdir(exist_ok=True)
    path.write_text("go-keyring-base64:" + base64.b64encode(json.dumps(login).encode()).decode(), encoding="utf-8")
    return path


def signed_out_home(tmp_path, monkeypatch):
    home = tmp_path / "userhome"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def test_the_launcher_and_the_adapter_name_the_same_keychain_entry():
    assert L.KEYCHAIN_LOGINS["antigravity"] == AntigravityAdapter.KEYCHAIN_ENTRY


def test_the_imported_sign_in_is_used_only_when_the_cli_left_no_token_file(tmp_path, monkeypatch):
    home = signed_out_home(tmp_path, monkeypatch)
    ad = AntigravityAdapter(login_path=exported(tmp_path))
    assert ad.credential_source() == str(tmp_path / "credentials" / "antigravity.login")
    legacy = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps(LOGIN), encoding="utf-8")
    assert ad.credential_source() == str(legacy)
    assert AntigravityAdapter().credential_source() == str(legacy)


def test_both_forms_of_one_sign_in_give_the_same_account_key(tmp_path, monkeypatch):
    home = signed_out_home(tmp_path, monkeypatch)
    from_keychain = AntigravityAdapter(login_path=exported(tmp_path)).account_fingerprint()
    legacy = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps(LOGIN), encoding="utf-8")
    assert from_keychain == AntigravityAdapter().account_fingerprint() and from_keychain.startswith("antigravity:login-v1-")


def test_its_tokens_count_as_secrets_to_scrub(tmp_path, monkeypatch):
    signed_out_home(tmp_path, monkeypatch)
    ad = AntigravityAdapter(login_path=exported(tmp_path))
    marks = set(ad.secret_markers(tmp_path / "call"))
    assert {"a" * 60, "r" * 60} <= marks and "someone@example.com" not in marks


@pytest.mark.skipif(sys.platform != "darwin", reason="needs the macOS keychain tool")
def test_prepare_puts_it_in_the_calls_own_keychain_and_cleanup_takes_it_away(tmp_path, monkeypatch):
    signed_out_home(tmp_path, monkeypatch)
    source = exported(tmp_path)
    ad = AntigravityAdapter(login_path=source)
    call = R.make_call_dir(tmp_path / "call")
    assert ad.prepare(call) == {}
    found = subprocess.run(R.sandboxed(call, ["/usr/bin/security", "find-generic-password", "-s", "gemini",
                                              "-a", "antigravity-unified", "-w"]),
                           env=R.child_env(call), capture_output=True, text=True, timeout=10)
    assert found.returncode == 0 and found.stdout.strip() == source.read_text(encoding="utf-8")
    assert (call / "home" / ".gemini" / "antigravity-unified-session").read_bytes() == b""
    assert not list(call.rglob("antigravity-oauth-token")) and not list(call.rglob("antigravity.login"))
    ad.cleanup(call)
    assert not (call / "home").exists()


def test_prepare_refuses_an_entry_that_is_not_one_plain_word(tmp_path, monkeypatch):
    signed_out_home(tmp_path, monkeypatch)
    source = exported(tmp_path)
    source.write_text('x" other-keychain\ndelete-keychain', encoding="utf-8")
    with pytest.raises(RuntimeError):
        AntigravityAdapter(login_path=source).prepare(R.make_call_dir(tmp_path / "call"))
