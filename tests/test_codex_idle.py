"""Exercise Arena's real watchdog and parser with a local, silent-then-answering CLI."""
import subprocess
from unittest import mock

from test_arena_core import CoreCase, arena


class CodexIdle(CoreCase):
    def trial(self, events, pause, *, timeout=2, **options):
        cli = self.tmp / "codex"
        cli.write_text("""#!/bin/sh
[ "$1" = warm ] && exit 0
printf '%s\\n' 'WARNING: This thread is configured to ask a human for approval.' >&2
""" + ''.join("printf '%s\\n' '" + line + "'\n" for line in events)
                       + f"sleep {pause}\n"
                       + """echo '{"type":"item.completed","item":{"type":"agent_message","id":"end","text":"final answer"}}'
""")
        cli.chmod(0o700)
        # macOS checks a newly written executable on its first launch, which at times takes
        # over a second: longer than the 0.6 s silence limit below. Launch it once untimed.
        subprocess.run([str(cli), "warm"], check=True, timeout=30)
        spec = dict(arena.DEFAULT_CFG["tools"]["codex"], cmd=[str(cli), "exec", "--json", "{prompt}"], continue_url="")
        run = arena.Run("silence", ["codex"])
        self.events = run.events
        with mock.patch.dict(arena.DEFAULT_CFG, idle_timeout=0.6), mock.patch.dict(arena.HEALTH_CACHE, {}, clear=True):
            arena.exec_tool(run, "codex", spec, "question", str(self.folder), timeout,
                            effort="xhigh", chat=True, attach="text", attach_n=1, **options)
        return arena.q("SELECT status, output, log FROM outputs WHERE run_id=?", (run.id,), one=True)

    progress = [
        '{"type":"thread.started","thread_id":"11111111-2222-3333-4444-555555555555"}',
        '{"type":"turn.started"}',
        '{"type":"item.completed","item":{"type":"agent_message","id":"intro","text":"checking"}}',
        '{"type":"item.started","item":{"type":"command_execution","command":"grep example"}}',
        '{"type":"item.completed","item":{"type":"command_execution","exit_code":0}}',
    ]

    def test_answer_after_quiet_turn(self):
        row = self.trial(self.progress, 0.95)
        self.assertEqual((row["status"], row["output"]), ("ok", "checking\n\nfinal answer"))
        self.assertIn("ask a human for approval", row["log"])
        self.assertEqual(row["log"].count("[waiting]"), 1)
        self.assertEqual(sum(bool(e.get("waiting")) for e in self.events), 1)
        self.assertEqual(sum(e["type"] == "done" for e in self.events), 1)

    def test_quiet_before_first_answer(self):
        row = self.trial(self.progress[:2], 0.85)
        self.assertEqual((row["status"], row["output"]), ("ok", "final answer"))

    def test_startup_warning_without_turn_still_times_out(self):
        row = self.trial(self.progress[:1], 1.5)
        self.assertEqual(row["status"], "idle_timeout")
        self.assertNotIn("[waiting]", row["log"])

    def test_completed_turn_does_not_extend_a_stuck_exit(self):
        row = self.trial(self.progress + ['{"type":"turn.completed"}'], 1.5)
        self.assertEqual(row["status"], "idle_timeout")

    def test_custom_idle_limit_remains_strict(self):
        row = self.trial(self.progress, 1.5, idle_timeout=0.5)
        self.assertEqual(row["status"], "idle_timeout")

    def test_total_timeout_is_never_extended(self):
        row = self.trial(self.progress, 4, timeout=1.2)
        self.assertEqual((row["status"], row["output"]), ("timeout", "checking"))
        self.assertEqual(row["log"].count("[waiting]"), 1)
        self.assertIn("[timeout]", row["log"])


class CodexTimeout(CoreCase):
    def test_only_codex_gets_the_longer_deadline(self):
        tools = ["claude", "codex", "antigravity"]
        cfg = arena.load_cfg()
        self.assertEqual(cfg["tools"]["codex"]["timeout"], 1800)
        with mock.patch.object(arena, "load_cfg", return_value=cfg), \
             mock.patch.dict(arena.RUNS, {}, clear=True), \
             mock.patch.object(arena.threading, "Thread") as threads:
            arena.start_run("question", tools, str(self.folder), "", efforts={"codex": "xhigh"})
            args = {call.kwargs["args"][1]: call.kwargs["args"] for call in threads.call_args_list}
            self.assertEqual({tool: a[5] for tool, a in args.items()},
                             {"claude": 600, "codex": 1800, "antigravity": 600})
            self.assertEqual(args["codex"][7], "xhigh")
            self.assertTrue(all(call.kwargs["kwargs"]["idle_timeout"] == 180
                                for call in threads.call_args_list))
