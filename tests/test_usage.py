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
