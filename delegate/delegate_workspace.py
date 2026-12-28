"""P1 fixed inputs: default readable scope, manifest and read-only view
(spec §3.1, §6.3.0). Nothing here writes to the source directory.
"""
import fnmatch
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from .delegate_policy import PolicyError, digest

MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_FILES = 20000
MAX_TOTAL_BYTES = 256 * 1024 * 1024
CREDENTIAL_PATTERNS = (
    ".env*", "*.pem", "*.key", "*.token", "*.p12", "*.pfx", "*.jks", "*.keystore",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*",
    ".npmrc", ".netrc", ".pypirc", ".git-credentials", "credentials.json", "kubeconfig",
    "antigravity-oauth-token", "auth.json",
)
# Files that are credentials because of where they are, whatever they are called.
# Matched against the end of the relative path, at any depth.
CREDENTIAL_PATHS = (
    ".aws/*", ".ssh/*", ".gnupg/*", ".kube/config", ".docker/config.json", ".config/gcloud/*",
)
# Runtime files of both systems. Users cannot un-exclude these.
PROTECTED_FILES = ("arena.db*", "delegate.db*", "arena_config*.json", "delegate_config*.json",
                   "arena.log*", "delegate.lock")
PROTECTED_DIRS = ("attachments", "staging", "runs", "backups")
COMPARE_MARKERS = ("arena.db", "arena_config.json")
SHARED_TEMP_DIRS = ("/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp")
GIT = "/usr/bin/git" if os.path.exists("/usr/bin/git") else "git"


class SnapshotChanged(Exception):
    code = "SNAPSHOT_CHANGED"


def _inside(child, parent):
    """True if child is equal to or inside parent, resilient to macOS case-insensitivity (R-07)."""
    c = Path(child)
    p = Path(parent)
    try:
        if p.exists() and c.exists():
            for cur in (c, *c.parents):
                try:
                    if os.path.samefile(cur, p):
                        return True
                except OSError:
                    continue
    except OSError:
        pass
    try:
        c.relative_to(p)
        return True
    except ValueError:
        pass
    # Fallback for non-existent paths on case-insensitive OS (macOS / Windows)
    c_parts = [os.path.normcase(part) for part in c.parts]
    p_parts = [os.path.normcase(part) for part in p.parts]
    if sys.platform == "darwin":
        c_parts = [part.lower() for part in c_parts]
        p_parts = [part.lower() for part in p_parts]
    return len(c_parts) >= len(p_parts) and c_parts[:len(p_parts)] == p_parts


def _match_any(name, patterns):
    """Case-insensitive glob match (protects case-insensitive filesystems like macOS APFS)."""
    low = name.lower()
    return any(fnmatch.fnmatchcase(low, pat.lower()) for pat in patterns)


def _is_credential(rel):
    """A credential by name, by place, or because it looks like an SSH private key:
    ``id_`` with no extension (``id_rsa``, ``id_custom``). ``id_utils.py`` is source code."""
    parts = [p.lower() for p in Path(rel).parts]
    name = parts[-1]
    if _match_any(name, CREDENTIAL_PATTERNS) or (name.startswith("id_") and "." not in name):
        return True
    for pattern in CREDENTIAL_PATHS:
        want = pattern.split("/")
        if len(parts) >= len(want) and all(fnmatch.fnmatchcase(got, w)
                                           for got, w in zip(parts[-len(want):], want)):
            return True
    return False


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _has_compare_marker_ci(directory):
    try:
        for entry in os.scandir(directory):
            if entry.name.lower() in COMPARE_MARKERS:
                return True
    except OSError:
        pass
    return False


def _candidates(root):
    """Git-tracked regular files, or every regular file for a non-Git directory."""
    if (root / ".git").exists():
        try:
            out = subprocess.run([GIT, "-C", str(root), "ls-files", "-z"], capture_output=True,
                                 timeout=20, check=True).stdout
            return sorted(p for p in out.decode("utf-8", "replace").split("\0") if p)
        except (OSError, subprocess.SubprocessError):
            pass
    found = []
    for base, dirs, files in os.walk(root):
        keep = []
        for d in sorted(dirs):
            if d == ".git":
                continue
            full = os.path.join(base, d)
            if os.path.islink(full):
                found.append(os.path.relpath(full, root))
            else:
                keep.append(d)
        dirs[:] = keep
        for name in sorted(files):
            found.append(os.path.relpath(os.path.join(base, name), root))
    return sorted(found)


def _protected(root, rel):
    parts = Path(rel).parts
    if not parts:
        return False
    if _match_any(parts[-1], PROTECTED_FILES):
        return True
    for depth, part in enumerate(parts[:-1]):
        if part.lower() in PROTECTED_DIRS:
            sibling_dir = root.joinpath(*parts[:depth])
            if _has_compare_marker_ci(sibling_dir):
                return True
    return False


def _has_symlink_component(root, rel):
    cur = root
    for part in Path(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _check_overlaps(root, data_root):
    """Reject cwd overlapping Delegate data root, dedicated Compare data roots, or shared temp dirs (§6.4)."""
    data_root = Path(data_root).resolve()
    if _inside(data_root, root) or _inside(root, data_root):
        raise PolicyError("DATA_ROOT_OVERLAP", "working directory overlaps the Delegate data root",
                          details={"field": "cwd"})
    compare_roots = [
        Path.home() / "Library" / "Application Support" / "AI Arena" / "Compare",
    ]
    if data_root.name.lower() == "delegate":
        compare_roots.append(data_root.parent / "Compare")
    for croot in compare_roots:
        resolved = croot.resolve()
        if _inside(resolved, root) or _inside(root, resolved):
            raise PolicyError("DATA_ROOT_OVERLAP", "working directory overlaps the Compare data root",
                              details={"field": "cwd"})
    for shared in SHARED_TEMP_DIRS:
        p = Path(shared)
        if p.exists():
            s = p.resolve()
            if _inside(root, s) or _inside(s, root):
                raise PolicyError("DATA_ROOT_OVERLAP", "working directory overlaps a shared temp directory",
                                  details={"field": "cwd"})
    tmpdir = Path(tempfile.gettempdir()).resolve()
    if root == tmpdir or _inside(tmpdir, root):
        raise PolicyError("DATA_ROOT_OVERLAP", "working directory overlaps the system temp root",
                          details={"field": "cwd"})


def _content_reason(path):
    """Why a file's bytes cannot go out as text, or None when all of it is UTF-8 text.
    The whole file is read (it is at most MAX_FILE_BYTES). Sampling the head let a scanned
    PDF through whose first NUL byte sat past 8 KiB (V329); files in another encoding
    reached the calls as replacement characters (V330)."""
    with open(path, "rb") as f:
        data = f.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:                       # grew since it was measured
        return "too_large"
    if b"\0" in data:
        return "binary"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "not_utf8"
    return None


def _fits(count, total, size):
    """Whether one more file of `size` bytes stays inside the manifest limits (D58)."""
    return count + 1 <= MAX_FILES and total + size <= MAX_TOTAL_BYTES


def _classify_file(root, rel, fits=None):
    """Return (reason_or_None, resolved_path_or_None, stat_or_None) for one candidate path.
    `fits(size)` is asked before the content is read, so a file the manifest has no room
    for is excluded as `over_budget` without reading it."""
    path = root / rel
    try:
        st = path.lstat()
        has_link = stat.S_ISLNK(st.st_mode) or _has_symlink_component(root, rel)
        if _protected(root, rel):
            return "system_protected", None, None
        if _is_credential(rel):
            return "credential_pattern", None, None
        resolved = path.resolve(strict=True)
        if not _inside(resolved, root):
            return "symlink_outside", None, None
        if has_link:
            resolved_rel = str(resolved.relative_to(root))
            if _protected(root, resolved_rel):
                return "system_protected", None, None
            if _is_credential(resolved_rel):
                return "credential_pattern", None, None
            st = resolved.stat()
        if not stat.S_ISREG(st.st_mode):
            return "not_regular", None, None
        if st.st_size > MAX_FILE_BYTES:
            return "too_large", None, None
        if fits is not None and not fits(st.st_size):
            return "over_budget", None, None
        reason = _content_reason(resolved)
        if reason:
            return reason, None, None
        return None, resolved, st
    except OSError:
        return "unreadable", None, None


def scan(cwd, data_root):
    """Local analysis only. Returns the manifest that the user confirms."""
    if not isinstance(cwd, str) or not cwd.strip():
        raise PolicyError("PLAN_INVALID", "working directory must be a non-empty string",
                          details={"field": "cwd"})
    root = Path(cwd).expanduser()
    if not root.is_absolute() or not root.is_dir():
        raise PolicyError("PLAN_INVALID", "working directory does not exist",
                          details={"field": "cwd"})
    root = root.resolve()
    _check_overlaps(root, data_root)
    files, excluded, total = [], [], 0
    # D58: candidates come in path order and each one is taken if it still fits. A file the
    # limits have no room for is excluded as `over_budget`; the directory is not refused.
    for rel in _candidates(root):
        if len(files) >= MAX_FILES:                      # full: nothing more can fit, skip the stat
            excluded.append({"path": rel, "reason": "over_budget"})
            continue
        reason, resolved, st = _classify_file(root, rel, lambda size: _fits(len(files), total, size))
        if reason:
            excluded.append({"path": rel, "reason": reason})
            continue
        files.append({"path": rel, "bytes": st.st_size, "mode": stat.S_IMODE(st.st_mode),
                      "sha256": _sha256(resolved)})
        total += st.st_size
    manifest = {"root": str(root), "files": files}
    return {"manifest": manifest, "scope_hash": digest(manifest), "excluded": excluded,
            "groups": [{"id": "workspace", "kind": "directory", "files": len(files), "bytes": total}]}


LEFT_OUT_ENTRIES_MAX = 40


def left_out(scan_result):
    """What the manifest limits had no room for (D67), by top-level entry and in path order, or
    None when nothing was. `files` counts the files of an entry that were left out, `included`
    those of it that are in the manifest: 0 means no task can see any of it. This is what the
    delegation keeps; the full list of excluded paths lives only in the preflight answer."""
    def top(path):
        return path.split("/", 1)[0] + "/" if "/" in path else path
    cut = {}
    for e in scan_result["excluded"]:
        if e["reason"] == "over_budget":
            cut[top(e["path"])] = cut.get(top(e["path"]), 0) + 1
    if not cut:
        return None
    kept = {}
    for f in scan_result["manifest"]["files"]:
        if top(f["path"]) in cut:
            kept[top(f["path"])] = kept.get(top(f["path"]), 0) + 1
    names = sorted(cut)
    return {"reason": "over_budget", "files": sum(cut.values()), "entries_total": len(names),
            "entries": [{"path": n, "files": cut[n], "included": kept.get(n, 0)}
                        for n in names[:LEFT_OUT_ENTRIES_MAX]]}


def materialize(manifest, dest):
    """Build the read-only view from the confirmed manifest, or fail without
    publishing anything. Only the approved version (h1) is ever used."""
    root = Path(manifest["root"]).resolve()
    dest = Path(dest)
    staging = dest.with_name(dest.name + ".building")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    try:
        for entry in manifest["files"]:
            rel = entry["path"]
            reason, resolved, st = _classify_file(root, rel)
            if reason is not None or resolved is None or st is None:
                raise SnapshotChanged(rel)
            if st.st_size != entry["bytes"] or stat.S_IMODE(st.st_mode) != entry["mode"]:
                raise SnapshotChanged(rel)
            dst = staging / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                if _sha256(resolved) != entry["sha256"]:
                    raise SnapshotChanged(rel)
                shutil.copyfile(resolved, dst)          # a copy, never a hard link
            except OSError:
                raise SnapshotChanged(rel)
            if _sha256(dst) != entry["sha256"]:
                raise SnapshotChanged(rel)
            os.chmod(dst, 0o400)
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging, dest)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return dest


def verify_view(manifest, view):
    """Integrity check before a call starts and before its result is sealed."""
    view = Path(view)
    if not view.is_dir():
        return False
    expected = set()
    for entry in manifest["files"]:
        rel = entry["path"]
        expected.add(rel)
        target = view / rel
        try:
            st = target.lstat()
            if not stat.S_ISREG(st.st_mode) or _has_symlink_component(view, rel):
                return False
            if _sha256(target) != entry["sha256"]:
                return False
        except OSError:
            return False
    # Reject any unexpected injected files or symlinks inside the view.
    actual = set()
    for base, dirs, files in os.walk(view):
        for d in dirs:
            if (Path(base) / d).is_symlink():
                return False
        for name in files:
            p = Path(base) / name
            if p.is_symlink():
                return False
            actual.add(os.path.relpath(p, view))
    return actual == expected


def check_drift(manifest):
    """Inspect source directory against approved manifest without changing inputs (§6.3.0 item 4)."""
    root = Path(manifest["root"])
    changed, deleted, added = [], [], []
    if not root.is_dir():
        return {"drifted": True, "changed": [], "deleted": [e["path"] for e in manifest["files"]], "added": []}
    known = {}
    for entry in manifest["files"]:
        rel = entry["path"]
        known[rel] = entry
        reason, resolved, _ = _classify_file(root, rel)
        if reason is not None or resolved is None:
            deleted.append(rel)
            continue
        try:
            if _sha256(resolved) != entry["sha256"]:
                changed.append(rel)
        except OSError:
            deleted.append(rel)
    # A file the approved manifest had no room for was excluded as `over_budget`; it is not
    # an addition. Judged against the approved count and size, the answer matches the scan's.
    count, total = len(manifest["files"]), sum(e["bytes"] for e in manifest["files"])
    for rel in _candidates(root):
        if rel in known:
            continue
        if count >= MAX_FILES:
            break
        reason, _, _ = _classify_file(root, rel, lambda size: _fits(count, total, size))
        if reason is None:
            added.append(rel)
    return {"drifted": bool(changed or deleted or added), "changed": changed, "deleted": deleted, "added": added}


TEXT_BUDGET = 256 * 1024


def _trim_utf8(data, limit):
    """Truncate bytes to at most ``limit`` without splitting a UTF-8 codepoint."""
    if len(data) <= limit:
        return data, False
    cut = limit
    # Back off past any trailing UTF-8 continuation bytes (10xxxxxx) and the incomplete leading byte.
    while cut > 0 and (data[cut] & 0xC0) == 0x80:
        cut -= 1
    return data[:cut], True


def select_paths(manifest, paths):
    """Manifest entries a task asked for, in the task's own order (v5.5 M55-001).
    ``None`` means the task named nothing: the whole manifest, in manifest order.
    An entry ending in ``/`` takes every file under that directory. Selection can
    only narrow the approved manifest, never reach outside it."""
    entries = manifest["files"]
    if paths is None:
        return list(entries)
    by_path = {e["path"]: e for e in entries}
    out, seen = [], set()
    for want in paths:
        hits = ([e for e in entries if e["path"].startswith(want)] if want.endswith("/")
                else [by_path[want]] if want in by_path else [])
        for entry in hits:
            if entry["path"] not in seen:
                seen.add(entry["path"])
                out.append(entry)
    return out


def materialize_selection(manifest, view, paths, dest):
    """Per-call, read-only copy of what ONE task selected, taken from the fixed
    view (v5.7 M57-001). The tool is shown this directory and nothing else, so
    the selection is a hard boundary. Returns the sub-manifest that
    ``verify_view`` checks the copy against."""
    view, dest = Path(view), Path(dest)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    chosen = select_paths(manifest, paths)
    for entry in chosen:
        dst = dest / entry["path"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(view / entry["path"], dst)      # a copy, never a hard link
        except OSError:
            raise SnapshotChanged(entry["path"])
        if _sha256(dst) != entry["sha256"]:
            raise SnapshotChanged(entry["path"])
        os.chmod(dst, 0o400)
    return {"root": manifest["root"], "files": chosen}


def unknown_paths(manifest, paths):
    """Requested entries that match no file of the manifest."""
    return [want for want in paths or [] if not select_paths(manifest, [want])]


def selection_summary(manifest, paths, budget=None):
    """Sizes of a task's selection from the manifest alone (no file is read).
    ``not_full`` counts the files a text budget would cut or leave out."""
    chosen = select_paths(manifest, paths)
    used = not_full = 0
    for entry in chosen:
        if budget is not None and used + entry["bytes"] > budget:
            not_full += 1
            used = budget
        else:
            used += entry["bytes"]
    return {"files": len(chosen), "bytes": sum(e["bytes"] for e in chosen), "not_full": not_full,
            "selected": paths is not None}


def extract_text(manifest, view, budget=TEXT_BUDGET, paths=None):
    """Text path (tier 1): file contents from the fixed view within a byte budget,
    the task's selection in its own order, or the whole manifest in manifest order.
    Truncation is always marked, never silent."""
    view = Path(view)
    files, used, omitted = [], 0, []
    for entry in select_paths(manifest, paths):
        if used >= budget:
            omitted.append(entry["path"])
            continue
        data = (view / entry["path"]).read_bytes()
        take, truncated = _trim_utf8(data, budget - used)
        if truncated and not take and len(data) > 0:
            omitted.append(entry["path"])
            continue
        used += len(take)
        files.append({"path": entry["path"], "sha256": entry["sha256"],
                      "text": take.decode("utf-8", "replace"), "truncated": truncated})
    return {"files": files, "omitted": omitted, "bytes": used, "budget": budget,
            "truncated": bool(omitted) or any(f["truncated"] for f in files)}
