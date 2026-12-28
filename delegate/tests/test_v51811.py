"""v5.18.11: material past the manifest limits is excluded, the directory is not refused (V332-V335).

Reported by the user on 2026-12-23: a working directory holding many files that were each under
the per-file limit failed the preflight with `PLAN_INVALID material is too large`. The limits
are raised (4 MiB a file, 20,000 files, 256 MiB) and a file the manifest has no room for is
excluded as `over_budget`. Offline only, no real CLI.
"""
from delegate import delegate_workspace as workspace
from delegate.tests.helpers import make

MIB = 1024 * 1024


def scan_dir(tmp_path, files):
    ws = tmp_path / "ws"
    ws.mkdir()
    for name, data in files.items():
        (ws / name).parent.mkdir(parents=True, exist_ok=True)
        (ws / name).write_bytes(data)
    root = tmp_path / "delegate_root"
    root.mkdir()
    out = workspace.scan(str(ws), root)
    return ([f["path"] for f in out["manifest"]["files"]],
            {e["path"]: e["reason"] for e in out["excluded"]}, out, ws)


def test_v332_the_limits_are_the_documented_ones():
    assert (workspace.MAX_FILE_BYTES, workspace.MAX_FILES, workspace.MAX_TOTAL_BYTES) == (4 * MIB, 20000, 256 * MIB)


def test_v332_a_file_up_to_the_file_limit_is_included_and_one_byte_more_is_not(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "MAX_FILE_BYTES", 1000)
    kept, excluded, _, _ = scan_dir(tmp_path, {"fits.txt": b"a" * 1000, "over.txt": b"a" * 1001})
    assert kept == ["fits.txt"] and excluded == {"over.txt": "too_large"}


def test_v333_files_past_the_total_size_are_excluded_in_path_order(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "MAX_TOTAL_BYTES", 250)
    kept, excluded, out, _ = scan_dir(tmp_path, {
        "a.txt": b"a" * 100, "b.txt": b"b" * 100, "c.txt": b"c" * 100, "d/small.txt": b"d" * 50, "e.txt": b"e"})
    assert kept == ["a.txt", "b.txt", "d/small.txt"]            # a later file that still fits is taken
    assert excluded == {"c.txt": "over_budget", "e.txt": "over_budget"}
    assert out["groups"][0] == {"id": "workspace", "kind": "directory", "files": 3, "bytes": 250}


def test_v333_files_past_the_file_count_are_excluded(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "MAX_FILES", 3)
    kept, excluded, _, _ = scan_dir(tmp_path, {"f%d.txt" % i: b"x" for i in range(6)})
    assert kept == ["f0.txt", "f1.txt", "f2.txt"]
    assert excluded == {"f3.txt": "over_budget", "f4.txt": "over_budget", "f5.txt": "over_budget"}


def test_v333_a_file_with_no_room_is_not_read(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "MAX_TOTAL_BYTES", 150)
    read = []
    real = workspace._content_reason
    monkeypatch.setattr(workspace, "_content_reason", lambda path: (read.append(path.name), real(path))[1])
    kept, excluded, _, _ = scan_dir(tmp_path, {"a.txt": b"a" * 100, "b.bin": b"\0" * 100, "c.txt": b"c" * 10})
    assert kept == ["a.txt", "c.txt"] and excluded == {"b.bin": "over_budget"}
    assert read == ["a.txt", "c.txt"]


def test_v333_the_same_directory_scans_to_the_same_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "MAX_TOTAL_BYTES", 300)
    _, _, first, ws = scan_dir(tmp_path, {"z/%02d.txt" % i: b"x" * 70 for i in range(9)})
    assert workspace.scan(str(ws), tmp_path / "delegate_root")["scope_hash"] == first["scope_hash"]


def test_v334_a_file_excluded_for_room_is_not_reported_as_added(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "MAX_TOTAL_BYTES", 250)
    _, excluded, out, ws = scan_dir(tmp_path, {"a.txt": b"a" * 100, "b.txt": b"b" * 100, "c.txt": b"c" * 100})
    assert excluded == {"c.txt": "over_budget"}
    assert workspace.check_drift(out["manifest"]) == {"drifted": False, "changed": [], "deleted": [], "added": []}
    (ws / "new_small.txt").write_bytes(b"n" * 50)            # fits in what is left: a real addition
    (ws / "new_big.txt").write_bytes(b"n" * 60)              # no room for it: the scan would exclude it too
    drift = workspace.check_drift(out["manifest"])
    assert drift["drifted"] and drift["added"] == ["new_small.txt"]


def test_v334_a_full_manifest_reports_no_additions(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "MAX_FILES", 2)
    _, _, out, ws = scan_dir(tmp_path, {"a.txt": b"a", "b.txt": b"b", "c.txt": b"c"})
    (ws / "d.txt").write_bytes(b"d")
    assert not workspace.check_drift(out["manifest"])["drifted"]


def test_v335_the_preflight_reports_what_the_limits_left_out(monkeypatch):
    e = make()
    try:
        status, pre = e.preflight()
        assert status == 200 and pre["excluded_over_budget"] == 0
        assert (pre["max_files"], pre["max_total_bytes"]) == (20000, 256 * MIB)
        monkeypatch.setattr(workspace, "MAX_TOTAL_BYTES", 250)
        for name in ("m1.txt", "m2.txt", "m3.txt", "m4.txt"):
            (e.work / name).write_bytes(b"m" * 100)
        status, pre = e.preflight()
        assert status == 200
        assert pre["excluded_over_budget"] >= 1
        assert pre["excluded_over_budget"] == sum(1 for x in pre["excluded"] if x["reason"] == "over_budget")
        assert pre["max_total_bytes"] == 250 and 0 < pre["groups"][0]["bytes"] <= 250
    finally:
        e.close()
