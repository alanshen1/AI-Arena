"""v5.18.10: a file goes out as text only when all of it is text (V329-V331).

The first real delegation after v5.18.9 (Defe432d978f8, 2026-12-22) sent a scanned PDF to four
calls as replacement characters: the old check looked for a NUL byte in the first 8192 bytes only,
and that file's first NUL sat at byte 8809. Offline only, no real CLI.
"""
from pathlib import Path

from delegate import delegate_workspace as workspace
from delegate.tests.helpers import make, run_to

HEAD = 8192          # what the old check sampled


def late_binary_pdf():
    """Shaped like the file that slipped through: a text-looking head, binary after 8 KiB."""
    head = b"%PDF-1.3\n" + b"% filler line of plain ASCII\n" * 400
    assert len(head) > HEAD and b"\0" not in head
    return head + bytes(range(256)) * 8


def scan_dir(tmp_path, files):
    ws = tmp_path / "ws"
    ws.mkdir()
    for name, data in files.items():
        (ws / name).write_bytes(data)
    root = tmp_path / "delegate_root"
    root.mkdir()
    out = workspace.scan(str(ws), root)
    return ([f["path"] for f in out["manifest"]["files"]],
            {e["path"]: e["reason"] for e in out["excluded"]}, out, ws)


def test_v329_binary_content_after_the_first_8k_is_excluded(tmp_path):
    straddle = b"a" * (HEAD - 1) + "日本語のメモ\n".encode("utf-8")       # a character across byte 8192
    included, excluded, out, ws = scan_dir(tmp_path, {
        "scan.pdf": late_binary_pdf(),
        "late-nul.txt": b"plain text\n" * 1000 + b"\0tail",
        "notes.md": "# 计划\n每周三次。\n".encode("utf-8"),
        "bom.txt": b"\xef\xbb\xbf" + "带签名的 UTF-8\n".encode("utf-8"),
        "straddle.txt": straddle,
        "empty.txt": b"",
    })
    assert excluded == {"scan.pdf": "binary", "late-nul.txt": "binary"}
    assert included == ["bom.txt", "empty.txt", "notes.md", "straddle.txt"]
    view = tmp_path / "view"
    workspace.materialize(out["manifest"], view)
    text = workspace.extract_text(out["manifest"], view)
    assert not text["truncated"] and all("\ufffd" not in f["text"] for f in text["files"])


def test_v330_text_that_is_not_utf8_is_excluded_under_its_own_reason(tmp_path):
    included, excluded, _, _ = scan_dir(tmp_path, {
        "sjis.txt": "体検の結果\n".encode("shift_jis"),
        "gbk.txt": "体检结果\n".encode("gbk"),
        "latin1.txt": "caf\xe9\n".encode("latin-1"),
        "packed.bin": bytes(range(1, 256)) * 4,            # no NUL anywhere, not text either
        "cut.txt": "结尾被截断".encode("utf-8")[:-1],       # ends inside a character
        "ascii.txt": b"plain\n",
    })
    assert included == ["ascii.txt"]
    assert excluded == {name: "not_utf8" for name in ("sjis.txt", "gbk.txt", "latin1.txt", "packed.bin", "cut.txt")}


def test_v331_no_call_receives_replacement_characters_and_a_changed_file_stops_the_view(tmp_path):
    e = make()
    try:
        (e.work / "scan.pdf").write_bytes(late_binary_pdf())
        (e.work / "sjis.txt").write_bytes("体検の結果\n".encode("shift_jis"))
        status, pre = e.preflight()
        assert status == 200
        reasons = {x["path"]: x["reason"] for x in pre["excluded"]}
        assert reasons["scan.pdf"] == "binary" and reasons["sjis.txt"] == "not_utf8"
        assert pre["groups"] == [{"id": "workspace", "kind": "directory", "files": 2, "bytes": 37}]
        did, snap = run_to(e, {"done"})
        assert snap["status"] == "done"
        prompts = sorted((e.tmp / "root" / "runs" / did / "calls").glob("*/prompt.txt"))
        assert len(prompts) >= 3
        for p in prompts:
            body = p.read_text(encoding="utf-8")
            assert "\ufffd" not in body and "%PDF" not in body, p
    finally:
        e.close()

    # A file that was text when the manifest was confirmed and is binary now does not get copied.
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_bytes(b"x" * 9000)
    root = tmp_path / "delegate_root"
    root.mkdir()
    out = workspace.scan(str(ws), root)
    (ws / "a.txt").write_bytes(b"x" * 8999 + b"\0")       # same size, same mode
    drift = workspace.check_drift(out["manifest"])
    assert drift["drifted"] and drift["deleted"] == ["a.txt"]
    try:
        workspace.materialize(out["manifest"], tmp_path / "view")
    except workspace.SnapshotChanged:
        pass
    else:
        raise AssertionError("a file that turned binary was copied into the view")
    assert not Path(tmp_path / "view").exists()
