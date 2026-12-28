"""v5.24.19: the header quota answers with the readings that have arrived and names the tools still being read."""
import threading
from pathlib import Path

from delegate import delegate_usage as usage

STATIC = Path(__file__).resolve().parents[1] / "static"
FAST = [{"key": "5h", "left": 90, "main": True}]
SLOW = [{"key": "week", "left": 4, "main": True}]


def slow_reader(gate, calls):
    def read():
        calls.append("slow")
        gate.wait(10)
        return SLOW
    return read


def test_fast_tools_are_answered_while_a_slow_one_is_still_read():
    gate, calls = threading.Event(), []
    hu = usage.HeaderUsage({}, readers={"claude": lambda: FAST, "antigravity": slow_reader(gate, calls)})
    first = hu.read(wait=0.3)
    assert first["tools"] == {"claude": {"windows": FAST, "checked_at": first["tools"]["claude"]["checked_at"]}}
    assert first["pending"] == ["antigravity"]
    again = hu.read(force=True, wait=0.1)          # joins the round in flight; never starts another
    assert again["pending"] == ["antigravity"] and calls == ["slow"]
    gate.set()
    done = hu.read(wait=5)
    assert "pending" not in done and done["tools"]["antigravity"]["windows"] == SLOW
    assert hu.read() == done and calls == ["slow"]  # now served from memory


def test_an_older_reading_stays_on_screen_while_its_tool_is_read_again(monkeypatch):
    gate, calls = threading.Event(), []
    gate.set()
    hu = usage.HeaderUsage({}, readers={"antigravity": slow_reader(gate, calls)})
    assert hu.read(wait=5)["tools"]["antigravity"]["windows"] == SLOW
    gate.clear()
    hu.at -= usage.TTL + 1
    during = hu.read(wait=0.2)
    assert during["pending"] == ["antigravity"] and during["tools"]["antigravity"]["windows"] == SLOW
    gate.set()
    assert "pending" not in hu.read(wait=5)


def test_a_reader_that_never_comes_back_is_given_up_on_and_its_late_answer_ignored(monkeypatch):
    gate, calls = threading.Event(), []
    hu = usage.HeaderUsage({}, readers={"antigravity": slow_reader(gate, calls)})
    assert hu.read(wait=0.2)["pending"] == ["antigravity"]
    hu.started -= usage.READ_SECONDS + 6
    hu.readers = {"antigravity": lambda: FAST}
    out = hu.read(force=True, wait=0.2)               # settles the old round as a timeout, nothing more
    assert out == {"tools": {"antigravity": {"error": "timeout"}}}
    gate.set()                                        # the old reader finally answers: too late to count
    hu.at -= usage.TTL + 1
    assert hu.read(wait=5)["tools"]["antigravity"]["windows"] == FAST


def test_no_readers_answers_at_once():
    assert usage.HeaderUsage({}, readers={}).read() == {"tools": {}}


def test_page_asks_again_while_tools_are_pending():
    js = (STATIC / "delegate.js").read_text(encoding="utf-8")
    assert "r.data.pending && r.data.pending.length" in js
    assert "setTimeout(function () { refreshUsage(false); }, 600)" in js
