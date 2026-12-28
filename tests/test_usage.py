"""Remaining-quota readers behind /api/usage: the three parsers, and the cache around them."""
import unittest
from unittest import mock

from test_antigravity_sync import arena  # shares the hermetic setup: fake home, temp arena.db, no network

CLAUDE_TEXT = """You are currently using your subscription to power your Claude Code usage

Current session: 96% used · resets Dec 21 at 6:40pm (Asia/Tokyo)
Current week (all models): 55% used · resets Dec 24 at 3am (Asia/Tokyo)
Current week (Fable): 66% used · resets Dec 24 at 3am (Asia/Tokyo)

What's contributing to your usage?
"""
CLAUDE_TEXT_2 = """Current session: 50% used · 52m of 5h · resets Dec 22 at 12:50am (Asia/Tokyo)
Current week (all models): 62% used · day 5 of 7 · resets Dec 24 at 3am (Asia/Tokyo)
Current week (Fable): 79% used · resets Dec 24 at 3am (Asia/Tokyo)
"""
CODEX_RESULT = {"rateLimits": {"primary": {"usedPercent": 3, "windowDurationMins": 300, "resetsAt": 1797853158},
                               "secondary": {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 1798336366}}}
AGY_JSON = {"command": {"data": {"groups": [
    {"name": "Gemini Models", "buckets": [
        {"window": "weekly", "remaining_fraction": 0.5521, "reset_time": "2026-12-27T01:57:57Z"},
        {"window": "5h", "remaining_fraction": 0.7581, "reset_time": "2026-12-21T10:09:46Z"}]},
    {"name": "Claude and GPT models", "buckets": [
        {"window": "weekly", "remaining_fraction": 1}, {"window": "5h", "remaining_fraction": 1}]}]}}}


class ParserTest(unittest.TestCase):
    def test_claude_text_becomes_remaining_percentages(self):
        w = arena.parse_claude_usage(CLAUDE_TEXT)
        self.assertEqual([(x["key"], x["left"], x["main"]) for x in w], [("5h", 4, True), ("week", 45, True), ("week", 34, False)])
        self.assertEqual(w[2]["name"], "Fable")
        self.assertEqual(w[0]["resets"], "Dec 21 at 6:40pm (Asia/Tokyo)")

    def test_claude_lines_with_extra_segments_before_the_reset(self):
        w = arena.parse_claude_usage(CLAUDE_TEXT_2)
        self.assertEqual([(x["key"], x["left"], x["main"]) for x in w], [("5h", 50, True), ("week", 38, True), ("week", 21, False)])
        self.assertEqual(w[0]["resets"], "Dec 22 at 12:50am (Asia/Tokyo)")
        self.assertEqual(arena.parse_claude_usage("Current session: 10% used"), [{"key": "5h", "left": 90, "main": True}])

    def test_claude_text_without_limits_gives_nothing(self):
        self.assertEqual(arena.parse_claude_usage("Not logged in"), [])

    def test_codex_limits(self):
        self.assertEqual(arena.parse_codex_limits(CODEX_RESULT),
                         [{"key": "5h", "left": 97, "main": True, "resets_at": 1797853158},
                          {"key": "week", "left": 60, "main": True, "resets_at": 1798336366}])
        self.assertEqual(arena.parse_codex_limits({"rateLimits": {"primary": None}}), [])

    def test_antigravity_groups_only_the_first_is_main(self):
        w = arena.parse_agy_usage(AGY_JSON)
        self.assertEqual([(x["key"], x["left"], x["main"]) for x in w],
                         [("5h", 76, True), ("week", 55, True), ("5h", 100, False), ("week", 100, False)])
        self.assertEqual(w[0]["resets_at"], 1797847786)
        self.assertNotIn("resets_at", w[2])

    def test_reader_is_chosen_by_the_command(self):
        self.assertEqual(arena.usage_kind({"cmd": ["/Users/x/.local/bin/codex", "exec"]}), "codex")
        self.assertEqual(arena.usage_kind({"cmd": ["agy", "-p"]}), "antigravity")
        self.assertIsNone(arena.usage_kind({"cmd": ["grok"]}))
        self.assertIsNone(arena.usage_kind({"cmd": ["codex"], "transport": "openai_responses"}))


class ClaudeModelsTest(unittest.TestCase):
    def test_opus_and_sonnet_5_6_can_be_chosen(self):
        models = {m["id"]: m["label"] for m in arena.DEFAULT_CFG["tools"]["claude"]["models"]}
        self.assertEqual(models["claude-opus-5-6"], "Opus 5.6")
        self.assertEqual(models["claude-sonnet-5-6"], "Sonnet 5.6")
        self.assertEqual(list(models)[:4], ["opus", "sonnet", "haiku", "fable"])


class ReadUsageTest(unittest.TestCase):
    def setUp(self):
        arena.USAGE_CACHE.update(at=0.0, tools={})
        cfg = {"tools": {"claude": {"cmd": ["claude"]}, "codex": {"cmd": ["codex"]}, "grok": {"cmd": ["grok"]}}}
        self.calls = []

        def reader(kind, result):
            def run(path):
                self.calls.append(kind)
                if isinstance(result, Exception):
                    raise result
                return result
            return run

        self.readers = {"claude": reader("claude", [{"key": "5h", "left": 4, "main": True}]),
                        "codex": reader("codex", [{"key": "week", "left": 60, "main": True}])}
        for p in (mock.patch.object(arena, "load_cfg", return_value=cfg),
                  mock.patch.object(arena, "enabled_tools", return_value=["claude", "codex", "grok"]),
                  mock.patch.object(arena, "which", side_effect=lambda exe: "/bin/" + exe),
                  mock.patch.dict(arena.USAGE_READERS, self.readers)):
            p.start()
            self.addCleanup(p.stop)
        self.reader = reader

    def test_reads_tools_that_have_a_reader_and_caches(self):
        out = arena.read_usage()
        self.assertEqual(sorted(out), ["claude", "codex"])
        self.assertEqual(out["claude"]["windows"][0]["left"], 4)
        arena.read_usage()
        arena.read_usage(force=True)  # younger than USAGE_MIN_GAP: still the cached reading
        self.assertEqual(sorted(self.calls), ["claude", "codex"])

    def test_forced_refresh_reads_again_once_the_gap_has_passed(self):
        arena.read_usage()
        arena.USAGE_CACHE["at"] -= arena.USAGE_MIN_GAP + 1
        arena.read_usage(force=True)
        self.assertEqual(len(self.calls), 4)

    def test_logged_out_is_reported_and_never_shown_as_a_stale_reading(self):
        arena.read_usage()
        arena.USAGE_CACHE["at"] = 0.0
        with mock.patch.dict(arena.USAGE_READERS, {"claude": self.reader("claude", arena.NotLoggedIn("claude"))}):
            out = arena.read_usage()
        self.assertEqual(out["claude"], {"error": "not_logged_in"})
        self.assertNotIn("error", out["codex"])

    def test_claude_reader_asks_about_login_only_when_no_window_was_read(self):
        def run(result, auth):
            def fake(argv, **_kw):
                asked.append(argv[1])
                if argv[1:3] == ["auth", "status"]:
                    return mock.Mock(stdout=auth, returncode=1)
                return mock.Mock(stdout=arena.json.dumps({"result": result}), returncode=0)
            return mock.patch.object(arena.subprocess, "run", side_effect=fake)

        asked = []
        with run("Estimated cost: $0.0000", '{"loggedIn": false}'):
            self.assertRaises(arena.NotLoggedIn, arena._usage_claude, "/bin/claude")
        with run("Estimated cost: $0.0000", '{"loggedIn": true}'):
            self.assertEqual(arena._usage_claude("/bin/claude"), [])
        with run("Estimated cost: $0.0000", "something else"):
            self.assertEqual(arena._usage_claude("/bin/claude"), [])
        asked.clear()
        with run("Current session: 40% used · resets 3pm", '{"loggedIn": false}'):
            self.assertEqual(arena._usage_claude("/bin/claude")[0]["left"], 60)
        self.assertEqual(asked, ["-p"])

    def test_codex_reader_asks_about_login_when_limits_cannot_be_read(self):
        def status(text):
            return mock.patch.object(arena.subprocess, "run", return_value=mock.Mock(stdout="", stderr=text, returncode=1))

        boom = mock.patch.object(arena, "_codex_limits", side_effect=RuntimeError("no answer"))
        with boom, status("Not logged in\n"):
            self.assertRaises(arena.NotLoggedIn, arena._usage_codex, "/bin/codex")
        with boom, status("Logged in using ChatGPT\n"):
            self.assertRaises(RuntimeError, arena._usage_codex, "/bin/codex")
        with mock.patch.object(arena, "_codex_limits", return_value=[]), status("Not logged in\n"):
            self.assertRaises(arena.NotLoggedIn, arena._usage_codex, "/bin/codex")
        good = [{"key": "5h", "left": 80, "main": True}]
        with mock.patch.object(arena, "_codex_limits", return_value=good), \
                mock.patch.object(arena, "codex_logged_out", side_effect=AssertionError("asked")):
            self.assertEqual(arena._usage_codex("/bin/codex"), good)

    def test_agy_reader_reads_the_sign_in_message(self):
        def run(stdout, stderr, rc):
            return mock.patch.object(arena.subprocess, "run", return_value=mock.Mock(stdout=stdout, stderr=stderr, returncode=rc))

        with run("", "Error: Please sign in to view account usage. Launch the CLI without arguments to sign in.\n", 1):
            self.assertRaises(arena.NotLoggedIn, arena._usage_agy, "/bin/agy")
        with run("", "Error: network unreachable\n", 1):
            self.assertRaises(ValueError, arena._usage_agy, "/bin/agy")
        ok = arena.json.dumps({"command": {"data": {"groups": [{"name": "G", "buckets": [{"window": "5h", "remaining_fraction": 0.5}]}]}}})
        with run(ok, "please sign in", 0):  # a reading that succeeded is never second-guessed
            self.assertEqual(arena._usage_agy("/bin/agy")[0]["left"], 50)

    def test_direct_reading_is_used_first_and_the_cli_only_when_it_gives_nothing(self):
        cli = mock.Mock(return_value=[{"key": "5h", "left": 1, "main": True}])
        good = [{"key": "5h", "left": 90, "main": True}]
        self.assertEqual(arena.direct_first(lambda: good, cli)("/bin/x"), good)
        cli.assert_not_called()
        self.assertEqual(arena.direct_first(lambda: [], cli)("/bin/x")[0]["left"], 1)
        self.assertEqual(arena.direct_first(mock.Mock(side_effect=OSError("offline")), cli)("/bin/x")[0]["left"], 1)
        out = arena.direct_first(lambda: [], mock.Mock(side_effect=arena.NotLoggedIn("claude")))
        self.assertRaises(arena.NotLoggedIn, out, "/bin/x")

    def test_direct_answers_are_parsed_into_windows(self):
        claude = arena.parse_claude_api_usage({
            "five_hour": {"utilization": 8.0, "resets_at": "2026-12-24T09:40:00+00:00"},
            "seven_day": {"utilization": 13.0, "resets_at": "2026-12-30T18:00:00+00:00"}, "seven_day_opus": None,
            "limits": [{"kind": "session", "percent": 8},
                       {"kind": "weekly_scoped", "percent": 14, "scope": {"model": {"display_name": "Fable"}}}]})
        self.assertEqual([(w["key"], w["left"], w["main"], w.get("name")) for w in claude],
                         [("5h", 92, True, None), ("week", 87, True, None), ("week", 86, False, "Fable")])
        self.assertEqual(claude[0]["resets_at"], 1798105200)
        self.assertEqual(arena.parse_claude_api_usage({"five_hour": {"utilization": True}, "seven_day": {"utilization": 140}}), [])
        codex = arena.parse_codex_api_usage({"rate_limit": {
            "primary_window": {"used_percent": 0, "limit_window_seconds": 18000, "reset_at": 1798108037},
            "secondary_window": {"used_percent": 91, "limit_window_seconds": 604800, "reset_at": 1798336365}}})
        self.assertEqual([(w["key"], w["left"], w["resets_at"]) for w in codex],
                         [("5h", 100, 1798108037), ("week", 9, 1798336365)])
        self.assertEqual(arena.parse_codex_api_usage({"rate_limit": None}), [])

    def test_tokens_are_only_taken_from_a_live_subscription_login(self):
        import base64, tempfile
        def jwt(exp):
            return "h." + base64.urlsafe_b64encode(arena.json.dumps({"exp": exp}).encode()).decode().rstrip("=") + ".s"
        now = arena.time.time()
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(arena.os.environ, {"CODEX_HOME": home}):
            auth = arena.Path(home) / "auth.json"
            self.assertIsNone(arena.codex_usage_token())
            auth.write_text(arena.json.dumps({"tokens": {"access_token": jwt(now + 3600), "account_id": "acct"}}))
            self.assertEqual(arena.codex_usage_token()[1], "acct")
            auth.write_text(arena.json.dumps({"tokens": {"access_token": jwt(now - 5)}}))
            self.assertIsNone(arena.codex_usage_token())
            auth.write_text(arena.json.dumps({"OPENAI_API_KEY": "k", "tokens": {"access_token": jwt(now + 3600)}}))
            self.assertIsNone(arena.codex_usage_token())
        def keychain(login):
            return mock.patch.object(arena.subprocess, "run", return_value=mock.Mock(
                returncode=0, stdout=arena.json.dumps({"claudeAiOauth": login})))
        nofile = mock.patch.object(arena.Path, "read_text", side_effect=OSError("none"))
        with mock.patch.object(arena.sys, "platform", "darwin"), nofile:
            with keychain({"accessToken": "t", "expiresAt": (now + 3600) * 1000}):
                self.assertEqual(arena.claude_usage_token(), "t")
                with mock.patch.dict(arena.os.environ, {"CLAUDE_CONFIG_DIR": "/elsewhere"}):
                    self.assertIsNone(arena.claude_usage_token())
            with keychain({"accessToken": "t", "expiresAt": (now - 5) * 1000}):
                self.assertIsNone(arena.claude_usage_token())
            with keychain({"accessToken": "", "loginEnded": True}):
                self.assertIsNone(arena.claude_usage_token())

    def test_direct_request_goes_only_to_the_provider_and_refuses_redirects(self):
        self.assertTrue(arena.CLAUDE_USAGE_URL.startswith("https://api.anthropic.com/"))
        self.assertTrue(arena.CODEX_USAGE_URL.startswith("https://chatgpt.com/"))
        seen = {}
        def fake(url, headers):
            seen.update(url=url, headers=headers)
            return {"five_hour": {"utilization": 50}}
        with mock.patch.object(arena, "claude_usage_token", return_value="tok"), mock.patch.object(arena, "_usage_get_json", fake):
            self.assertEqual(arena._claude_api_windows()[0]["left"], 50)
        self.assertEqual(seen["url"], arena.CLAUDE_USAGE_URL)
        self.assertEqual(seen["headers"]["User-Agent"], "AI-Arena")
        with mock.patch.object(arena, "claude_usage_token", return_value=None), \
                mock.patch.object(arena, "_usage_get_json", side_effect=AssertionError("requested without a token")):
            self.assertEqual(arena._claude_api_windows(), [])

    def test_fast_tools_are_answered_while_a_slow_one_is_still_read(self):
        import threading
        gate = threading.Event()
        def slow(path):
            self.calls.append("slow")
            gate.wait(10)
            return [{"key": "week", "left": 60, "main": True}]
        with mock.patch.dict(arena.USAGE_READERS, {"codex": slow}):
            first = arena.read_usage_state(wait=0.3)
            self.assertEqual(sorted(first["tools"]), ["claude"])
            self.assertEqual(first["pending"], ["codex"])
            again = arena.read_usage_state(force=True, wait=0.1)  # joins the round in flight, starts no other
            self.assertEqual(again["pending"], ["codex"])
            gate.set()
            done = arena.read_usage_state(wait=5)
        self.assertEqual(done["pending"], [])
        self.assertEqual(done["tools"]["codex"]["windows"][0]["left"], 60)
        self.assertEqual(sorted(self.calls), ["claude", "slow"])

    def test_answers_when_the_first_reading_arrives_without_waiting_out_the_limit(self):
        import threading
        gate = threading.Event()
        def slow(path):
            gate.wait(10)
            return [{"key": "week", "left": 60, "main": True}]
        with mock.patch.dict(arena.USAGE_READERS, {"codex": slow}), mock.patch.object(arena, "USAGE_FIRST_WAIT", 5.0):
            began = arena.time.monotonic()
            first = arena.read_usage_state()
            self.assertLess(arena.time.monotonic() - began, 2.0)
            self.assertEqual((sorted(first["tools"]), first["pending"]), (["claude"], ["codex"]))
            gate.set()
            self.assertEqual(sorted(arena.read_usage()), ["claude", "codex"])  # read_usage still waits for all

    def test_page_asks_again_while_tools_are_pending(self):
        for src in (arena.PAGE, (arena.HERE / "arena.html").read_text(encoding="utf-8")):
            self.assertIn("more=!!(d.pending&&d.pending.length)", src)
            self.assertIn("if(more)setTimeout(()=>refreshUsage(false),600)", src)

    def test_page_names_the_login_command_of_each_tool(self):
        for src in (arena.PAGE, (arena.HERE / "arena.html").read_text(encoding="utf-8")):
            for cmd in ("claude auth login", "codex login", "agy login"):
                self.assertIn(cmd, src)

    def test_page_draws_the_logged_out_chip_in_every_language(self):
        for src in (arena.PAGE, (arena.HERE / "arena.html").read_text(encoding="utf-8")):
            self.assertIn("u.error==='not_logged_in'", src)
            self.assertIn("capOut(USAGE[t])||capLeft(USAGE[t])!=null", src)
            self.assertIn(".cap.out b", src)
        for code in arena.LANGS:
            for key in ("cap.out", "cap.outHint", "cap.outHint0"):
                self.assertTrue(arena.LOCALES[code]["ui"].get(key), (code, key))

    def test_failed_reading_keeps_the_last_good_one_as_stale(self):
        arena.read_usage()
        arena.USAGE_CACHE["at"] = 0.0
        with mock.patch.dict(arena.USAGE_READERS, {"codex": self.reader("codex", RuntimeError("boom"))}):
            out = arena.read_usage()
        self.assertTrue(out["codex"]["stale"])
        self.assertEqual(out["codex"]["windows"][0]["left"], 60)
        self.assertNotIn("stale", out["claude"])

    def test_first_failure_reports_an_error_without_windows(self):
        with mock.patch.dict(arena.USAGE_READERS, {"codex": self.reader("codex", [])}):
            out = arena.read_usage()
        self.assertEqual(out["codex"], {"error": "unreadable"})


if __name__ == "__main__":
    unittest.main()
