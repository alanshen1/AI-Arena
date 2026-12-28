"""v5.16.3: the user's rulings on what v5.16 had settled by itself (V307-V308).

A URL that carries a secret is a secret; a credential file that is not JSON is still watched
for as a whole; a rebind that sends material nowhere new is not reported as a new destination.
"""
import json

from delegate import delegate_adapters as adapters
from delegate.tests.helpers import make, url


# ---------------------------------------------------------------- M5163-001 (V307)
def test_v307_urls_that_carry_a_secret_and_plain_text_credentials_stay_watched():
    doc = json.dumps({
        "token_uri": "https://oauth2.googleapis.com/token",
        "docs": "https://developers.example.com/identity/protocols/oauth2",
        "hook": "https://hooks.example.com/notify?key=sk_live_0123456789abcdef",
        "proxy": "https://deploy:pw0123456789abcdef@proxy.example.com/v1",
        "fragment": "https://app.example.com/callback#access_token=abcdef0123456789",
        "refresh_token": "1//0gRealRefreshTokenValue1234567890abcdef",
    })
    found = set(adapters._extract_tokens(doc))
    assert "https://hooks.example.com/notify?key=sk_live_0123456789abcdef" in found
    assert "https://deploy:pw0123456789abcdef@proxy.example.com/v1" in found
    assert "https://app.example.com/callback#access_token=abcdef0123456789" in found
    assert "1//0gRealRefreshTokenValue1234567890abcdef" in found
    assert "https://oauth2.googleapis.com/token" not in found
    assert "https://developers.example.com/identity/protocols/oauth2" not in found

    # Not JSON: the whole text is the marker, as it was before v5.16, spaces or not.
    plain = "machine api.example.com\n  login deploy\n  password s3cr3t-0123456789"
    assert adapters._extract_tokens(plain) == (plain,)
    assert adapters._extract_tokens("https://oauth2.googleapis.com/token") == ()
    assert adapters._extract_tokens("https://h.example.com/x?token=0123456789abcdef") == (
        "https://h.example.com/x?token=0123456789abcdef",)


# ---------------------------------------------------------------- M5163-002 (V308)
def test_v308_only_a_rebind_to_another_tool_or_model_is_a_new_destination():
    e = make({"tasks": {"T01": {"fail": True}}})
    try:
        did = e.create(pattern="routing", call_limit=8)
        snap = e.wait(did, ["awaiting_approval"])
        slot = next(r for r in snap["roles"] if r["role"] == "Subagents")
        other = next(t for t in ("codex", "antigravity", "claude") if t != slot["tool"])
        assert e.approve(snap)[0] == 200
        failed = e.wait(did, ["needs_attention"])

        def flows():
            with e.app.engine.lock:
                return json.loads(e.app.engine._row(did)["scope_json"]).get("rebound_flows") or []

        effort = "high" if slot["effort"] != "high" else "default"
        status, body = e.post(url(did, "/rebind"), {
            "expected_revision": failed["revision"], "role": "Subagents", "slot_id": slot["slot_id"],
            "binding": {"tool": slot["tool"], "model": slot["model"], "effort": effort}})
        assert status == 200, body
        assert flows() == []                             # same tool, same model: nothing goes anywhere new

        now = e.get(url(did))[1]
        status, body = e.post(url(did, "/rebind"), {
            "expected_revision": now["revision"], "role": "Subagents", "slot_id": slot["slot_id"],
            "binding": {"tool": other, "model": "default"}})
        assert status == 200, body
        assert [(f["tool"], f["slot_id"]) for f in flows()] == [(other, slot["slot_id"])]
    finally:
        e.close()
