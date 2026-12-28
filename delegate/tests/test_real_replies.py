"""Regression on real model replies that once failed, replayed through today's parser.

The fixture is the reply text the Antigravity adapter extracted from call
I4399b2758889 (run Dacb8bdc00a2d, T02, attempt 1, 2026-12-21 10:18). It was
rejected then as ``result_invalid``: the summary quoted source text in bare
double quotes. V220 covers that failure with a hand-written text of the same
shape; this test pins the reply itself. No model is called.

Spec v5.11.2 §3.2, §3.3; case V261 (v5.15.8).
"""
import json
from pathlib import Path

import pytest

from delegate import delegate_prompts as prompts

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def reply(name):
    return (FIXTURES / name).read_text(encoding="utf-8").strip()


def test_the_rejected_reply_of_run_Dacb8bdc00a2d_is_now_accepted_as_repaired():
    text = reply("reply_Dacb8bdc00a2d_T02_1.txt")
    with pytest.raises(json.JSONDecodeError):          # still not strict JSON: it needs the repair
        json.loads(text)
    result = prompts.parse_result(text)
    assert result["format_repaired"] is True
    assert set(result) == {"summary", "evidence", "unresolved", "checks", "format_repaired"}
    # The quoted source text survives as written, quotes included, and the string is not cut there.
    assert '（`"The agent should figure out the conventions"`）面向人类操作者' in result["summary"]
    assert len(result["summary"]) == 6697
    assert (len(result["evidence"]), len(result["unresolved"]), len(result["checks"])) == (10, 0, 5)
