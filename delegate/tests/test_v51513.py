"""v5.15.13: the activity log of a running call (V280-V283; A10 of the independent review of
v5.15.7). Scripted stand-in CLI and hand-built lines only; no model is called. The lines that
stand for real CLIs follow their documented shapes; none was captured from a real run.
"""
import hashlib
import json
import re
import time

from delegate import delegate_progress as progress
from delegate.tests.helpers import make, run_to, task, url, wait_for

LINE = re.compile(r"\d\d:\d\d [A-Za-z][A-Za-z0-9_.:/-]* \d+B")


def kind(raw, **kw):
    line = progress.activity_line(raw if isinstance(raw, bytes) else json.dumps(raw).encode(), 0.0, **kw)
    return line.decode("ascii").split(" ")[1]


def stream_of(e, did):
    return e.get(url(did))[1]["streams"]


def rows(e, did, where="1"):
    return [dict(r) for r in e.app.store.conn.execute(
        "SELECT * FROM delegate_artifacts WHERE delegation_id=? AND kind='progress' AND " + where, (did,))]


def progress_events(e, did):
    return [json.loads(r[0]) for r in e.app.store.conn.execute(
        "SELECT payload_json FROM delegate_events WHERE delegation_id=? AND kind='output_progress' ORDER BY seq",
        (did,))]


def emits(*kinds, pause=0.25):
    return [[{"type": k, "text": "model words that must never be published /Users/x/secret.txt"}, pause]
            for k in kinds]


# ---------------------------------------------------------------- M51513-001 (V280)
def test_a_line_of_the_log_names_the_kind_of_event_and_its_size_and_nothing_of_its_content():
    secret = "sk-live-0123456789abcdef"
    claude = {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "see /Users/alan/private.txt " + secret},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "/Users/alan/private.txt"}}]}}
    raw = json.dumps(claude).encode()
    line = progress.activity_line(raw, 75.4)
    assert line == ("01:15 assistant/text/tool_use/Read %dB\n" % len(raw)).encode()
    assert kind({"type": "system", "subtype": "init", "cwd": "/Users/alan", "session_id": "abc"}) == "system/init"
    assert kind({"type": "result", "subtype": "success", "result": "x"}) == "result/success"
    assert kind({"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}}) == \
        "item.completed/agent_message"
    assert kind({"type": "turn.completed", "usage": {"input_tokens": 3}}) == "turn.completed"
    assert kind(b"plain words, not JSON\n") == "text" and kind(b'{"broken": ') == "text"
    assert kind({"no": "type"}) == "json" and kind([1, 2]) == "json"
    # only identifier-shaped values are taken: nothing a model or a file could have written at length
    assert kind({"type": "a b"}) == "json" and kind({"type": "x" * 41}) == "json" and kind({"type": 7}) == "json"
    assert kind({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "rm -rf /"}]}}) == \
        "assistant/tool_use"
    assert kind({"type": secret}, markers=[secret]) == "withheld"            # a known secret never leaves
    assert progress.activity_line(b"  \n", 0.0) is None                       # blank lines are not events
    for sample in (raw, b"plain", json.dumps({"type": "item.completed", "item": {"type": "x"}}).encode()):
        out = progress.activity_line(sample, 3599.0)
        assert LINE.fullmatch(out.decode("ascii").rstrip("\n")) and out.endswith(b"\n")
        assert secret.encode() not in out and b"private" not in out


# ---------------------------------------------------------------- M51513-002 (V281; V65)
def test_a_running_call_publishes_its_log_in_steps_and_seals_it_when_it_ends():
    e = make({"tasks": {"T01": {"emit": emits("alpha", "beta", "gamma", pause=0.3), "sleep": 0.2}}})
    try:
        e.app.engine.progress_interval = 0.05
        did = e.create(pattern="routing")
        e.approve(e.wait(did, ["awaiting_approval"]))
        live = wait_for(lambda: [s for s in stream_of(e, did) if s["task_id"] == "T01" and s["published_bytes"]])[0]
        aid = live["artifact_id"]
        row = rows(e, did, "id='%s'" % aid)[0]
        assert (row["state"], row["sha256"], row["purged_at"]) == ("streaming", None, None)
        assert row["relative_path"].startswith("progress/") and row["relative_path"].endswith(".log.part") and live["invocation_id"] == row["invocation_id"]
        part = e.get(url(did, "/artifacts/" + aid))[1]
        assert part["state"] == "streaming" and part["sha256"] is None
        assert part["bytes"] == len(part["text"]) >= live["published_bytes"]
        assert part["text"].endswith("\n") and part["text"].split("\n")[0].split(" ")[1] == "alpha"
        ahead = e.get(url(did, "/artifacts/%s?start=0&end=100000" % aid))[1]
        assert ahead["end"] == ahead["bytes"] and len(ahead["text"]) == ahead["bytes"]   # never past what is published
        done = e.wait(did, ["done"])
        assert stream_of(e, did) == [] and "streams" in done
        sealed = rows(e, did, "id='%s'" % aid)[0]
        whole = e.get(url(did, "/artifacts/" + aid))[1]
        assert sealed["state"] == "sealed" and sealed["bytes"] == sealed["published_bytes"] == whole["bytes"]
        assert sealed["sha256"] == hashlib.sha256(whole["text"].encode()).hexdigest() == whole["sha256"]
        assert sealed["relative_path"].endswith(".log") and whole["text"].startswith(part["text"])
        lines = whole["text"].splitlines()
        assert [l.split(" ")[1] for l in lines] == ["alpha", "beta", "gamma", "json"]     # three events, then the reply
        assert all(LINE.fullmatch(l) for l in lines) and "model words" not in whole["text"]
        steps = [p["published_bytes"] for p in progress_events(e, did) if p["artifact_id"] == aid]
        assert len(steps) >= 3 and steps == sorted(set(steps)) and steps[-1] == sealed["bytes"]
        assert all(whole["text"][:n].endswith("\n") for n in steps)                        # whole lines only
        assert all(p["invocation_id"] == sealed["invocation_id"] for p in progress_events(e, did)
                   if p["artifact_id"] == aid)
        every = rows(e, did)
        assert len(every) == 3 and all(r["state"] == "sealed" for r in every)             # plan, task, synthesis
        assert task(done, "T01")["status"] == "done"
    finally:
        e.close()


def test_progress_is_announced_at_most_once_a_second_for_each_call():
    e = make({"tasks": {"T01": {"emit": emits(*["tick"] * 12, pause=0.15)}}})
    try:
        did, done = run_to(e, ["done"], pattern="routing")
        inv = e.app.store.conn.execute("SELECT id FROM delegate_invocations WHERE delegation_id=? AND task_id='T01'",
                                       (did,)).fetchone()[0]
        at = [r[0] for r in e.app.store.conn.execute(
            "SELECT created_at FROM delegate_events WHERE delegation_id=? AND kind='output_progress' "
            "AND json_extract(payload_json,'$.invocation_id')=? ORDER BY seq", (did, inv))]
        assert 2 <= len(at) <= 4, at                                          # 1.8 s of output, not 13 notices
        assert all(b - a >= 0.95 for a, b in zip(at, at[1:-1]))              # the closing one may follow at once
    finally:
        e.close()


# ---------------------------------------------------------------- M51513-003 (V282; V11)
def test_a_reader_merges_by_offset_and_a_repeated_notice_adds_nothing():
    e = make({"tasks": {"T01": {"emit": emits("a", "b", "c", pause=0.3)}}})
    try:
        e.app.engine.progress_interval = 0.05
        did, done = run_to(e, ["done"], pattern="routing")
        inv = e.app.store.conn.execute("SELECT id FROM delegate_invocations WHERE delegation_id=? AND task_id='T01'",
                                       (did,)).fetchone()[0]
        notices = [p for p in progress_events(e, did) if p["invocation_id"] == inv]
        aid = notices[0]["artifact_id"]
        whole = e.get(url(did, "/artifacts/" + aid))[1]["text"]
        have = ""
        for notice in notices + notices[::-1] + notices:                     # late and repeated frames
            if notice["published_bytes"] <= len(have):
                continue
            got = e.get(url(did, "/artifacts/%s?start=%d&end=%d" % (aid, len(have), notice["published_bytes"])))[1]
            assert got["start"] == len(have) and got["end"] == notice["published_bytes"]
            have += got["text"]
        assert have == whole
        first, last = notices[0]["published_bytes"], notices[-1]["published_bytes"]
        tail = e.get(url(did, "/artifacts/%s?start=%d&end=%d" % (aid, first, last)))[1]["text"]
        assert whole[:first] + tail == whole and len(tail) == last - first   # a held prefix needs only the rest
        assert e.get(url(did, "/artifacts/%s?start=%d" % (aid, last + 50)))[1]["text"] == ""
    finally:
        e.close()


# ---------------------------------------------------------------- M51513-004 (V283)
def test_a_log_left_open_by_a_stopped_service_is_abandoned_and_never_evidence():
    e = make({"tasks": {"T01": {"emit": emits("alpha", "beta", pause=0.2), "sleep": 8}}})
    try:
        e.app.engine.progress_interval = 0.05
        did = e.create(pattern="routing")
        e.approve(e.wait(did, ["awaiting_approval"]))
        live = wait_for(lambda: [s for s in stream_of(e, did) if s["task_id"] == "T01" and s["published_bytes"]])[0]
        aid = live["artifact_id"]
        seen = e.get(url(did, "/artifacts/" + aid))[1]["text"]
        e.restart()                                                           # the call dies with the service
        left = rows(e, did, "id='%s'" % aid)[0]
        assert (left["state"], left["sha256"]) == ("abandoned", None)
        assert e.get(url(did))[1]["streams"] == []
        kept = e.get(url(did, "/artifacts/" + aid))[1]
        assert kept["state"] == "abandoned" and kept["text"].startswith(seen)  # still there to look at
        assert rows(e, did, "state='streaming'") == []
        snap = e.get(url(did))[1]
        assert snap["status"] == "interrupted"
        status, out = e.post(url(did, "/cancel"), {})
        assert status == 200, out
        e.wait(did, ["canceled"])
    finally:
        e.close()


def test_a_finished_delegation_with_logs_can_still_be_purged():
    e = make()
    try:
        did, done = run_to(e, ["done"])
        logs = rows(e, did)
        assert len(logs) == 5 and all(r["state"] == "sealed" for r in logs)   # plan, three tasks, synthesis
        preview = e.get(url(did, "/delete-preview"))[1]
        status, out = e.post(url(did, "/delete"), {"mode": "purge_files", "delete_digest": preview["delete_digest"]})
        assert status == 202, out
        assert all(r["purged_at"] is not None for r in rows(e, did))
        assert e.get(url(did, "/artifacts/" + logs[0]["id"]))[0] == 410
    finally:
        e.close()
