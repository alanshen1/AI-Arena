"""v5.24.26: a header quota request answers as soon as a reading comes in, not after a fixed wait."""
import threading
import time

from delegate import delegate_usage as usage

FAST = [{"key": "5h", "left": 90, "main": True}]
SLOW = [{"key": "week", "left": 4, "main": True}]


def gated(gate, windows):
    def read():
        gate.wait(10)
        return windows
    return read


def test_answers_when_the_first_reading_arrives_without_waiting_out_the_limit(monkeypatch):
    monkeypatch.setattr(usage, "FIRST_WAIT", 5.0)
    slow = threading.Event()
    hu = usage.HeaderUsage({}, readers={"claude": lambda: FAST, "antigravity": gated(slow, SLOW)})
    began = time.monotonic()
    first = hu.read()
    assert time.monotonic() - began < 2.0            # well short of FIRST_WAIT
    assert sorted(first["tools"]) == ["claude"] and first["pending"] == ["antigravity"]
    threading.Timer(0.3, slow.set).start()
    began = time.monotonic()
    second = hu.read()                               # a follow-up waits for the next arrival, then answers
    assert 0.2 < time.monotonic() - began < 2.0
    assert "pending" not in second and second["tools"]["antigravity"]["windows"] == SLOW


def test_readings_that_arrive_together_come_back_in_one_answer():
    hu = usage.HeaderUsage({}, readers={"claude": lambda: FAST, "codex": lambda: FAST})
    out = hu.read()
    assert "pending" not in out and sorted(out["tools"]) == ["claude", "codex"]


def test_nothing_arriving_still_answers_at_the_limit(monkeypatch):
    monkeypatch.setattr(usage, "FIRST_WAIT", 0.2)
    gate = threading.Event()
    hu = usage.HeaderUsage({}, readers={"antigravity": gated(gate, SLOW)})
    began = time.monotonic()
    assert hu.read() == {"tools": {}, "pending": ["antigravity"]}
    assert 0.15 < time.monotonic() - began < 1.5
    gate.set()


def test_an_explicit_wait_still_asks_for_the_whole_round():
    gate = threading.Event()
    hu = usage.HeaderUsage({}, readers={"claude": lambda: FAST, "antigravity": gated(gate, SLOW)})
    threading.Timer(0.3, gate.set).start()
    out = hu.read(wait=5)
    assert "pending" not in out and sorted(out["tools"]) == ["antigravity", "claude"]
