"""v5.15.15: the self-contained build of Delegate.app (V284-V286, V402).

The build needs swiftc and codesign, and V285 starts the built app, which needs a
logged-in desktop session. Both are skipped where that is missing. Nothing here touches
the Delegate.app in the project folder, the real data root or the real log, and the
service is started with the stand-in CLI, so no model is called.
"""
import os
import plistlib
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

import pytest

from delegate import SPEC_VERSION
from delegate.delegate_server import control_call
from delegate.tests.helpers import FAKE

PACKAGE = Path(__file__).resolve().parents[1]
PROJECT = PACKAGE.parent
BUILD = PACKAGE / "assets" / "macapp" / "build.sh"

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("swiftc") or not shutil.which("lipo"),
    reason="building Delegate.app needs macOS with the Swift compiler")


def build(*args):
    return subprocess.run(["/bin/bash", str(BUILD), *args], capture_output=True, text=True, timeout=900)


@pytest.fixture(scope="module")
def dist(tmp_path_factory):
    out = tmp_path_factory.mktemp("dist")
    done = build("--dist", str(out))
    assert done.returncode == 0, done.stderr[-3000:]
    return out


def service_files():
    """What the service runs from, relative to the delegate folder."""
    found = {p.name for p in PACKAGE.glob("*.py")}
    for folder in ("static", "schema"):
        for p in (PACKAGE / folder).rglob("*"):
            if p.is_file() and p.name != ".DS_Store" and "__pycache__" not in p.parts:
                found.add(str(p.relative_to(PACKAGE)))
    return found


def test_v284_dist_build_carries_the_service(dist):
    app = dist / "Delegate.app"
    bundled = app / "Contents" / "Resources" / "delegate"
    present = {str(p.relative_to(bundled)) for p in bundled.rglob("*") if p.is_file()}
    assert present == service_files()                 # nothing missing, nothing extra
    for name in present:
        assert (bundled / name).read_bytes() == (PACKAGE / name).read_bytes(), name
    assert not (bundled / "tests").exists() and not (bundled / "assets").exists()

    info = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
    assert info["CFBundleShortVersionString"] == SPEC_VERSION
    assert info["CFBundleVersion"] == SPEC_VERSION
    assert info["LSMinimumSystemVersionByArchitecture"] == {"x86_64": "13.0"}

    binary = app / "Contents" / "MacOS" / "Delegate"
    archs = subprocess.run(["lipo", "-archs", str(binary)], capture_output=True, text=True).stdout.split()
    assert sorted(archs) == ["arm64", "x86_64"]
    assert subprocess.run(["codesign", "--verify", "--strict", str(app)]).returncode == 0

    archive = dist / ("Delegate-%s.zip" % SPEC_VERSION)
    with zipfile.ZipFile(archive) as z:
        names = set(z.namelist())
    assert "Delegate.app/Contents/MacOS/Delegate" in names
    assert "Delegate.app/Contents/Resources/delegate/delegate_server.py" in names
    assert "Delegate.app/Contents/_CodeSignature/CodeResources" in names
    assert not any("/tests/" in n or "__pycache__" in n for n in names)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def status(root):
    try:
        reply = control_call(root, {"op": "status"})
    except OSError:
        return None
    return reply if reply.get("ok") else None


def wait_until(fn, seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(0.3)
    return fn()


def test_v285_packaged_app_runs_its_own_copy_from_any_folder(dist):
    session = subprocess.run(["launchctl", "managername"], capture_output=True, text=True).stdout.strip()
    if session != "Aqua":
        pytest.skip("starting the app needs a logged-in desktop session")
    tmp = Path(tempfile.mkdtemp(prefix="dlg"))        # short path: the control socket lives under it
    app = tmp / "moved" / "Delegate.app"              # a folder with no delegate folder beside the app
    shutil.copytree(dist / "Delegate.app", app, symlinks=True)
    root, log, port = tmp / "root", tmp / "app.log", free_port()
    env = dict(os.environ, DELEGATE_LOG_PATH=str(log))
    env.pop("DELEGATE_DATA_ROOT", None)
    proc = subprocess.Popen(
        [str(app / "Contents" / "MacOS" / "Delegate"), "--no-browser", "--data-root", str(root),
         "--port", str(port), "--no-readmit", "--fake-cli", FAKE], env=env)
    try:
        info = wait_until(lambda: status(root), 60)
        assert info, log.read_text(errors="replace")[-2000:] if log.exists() else "no log"
        assert info["port"] == port
        # The control channel answers before the service prints its start line, so wait for it.
        started = "Delegate %s on http://127.0.0.1:%d" % (SPEC_VERSION, port)
        assert wait_until(lambda: started in log.read_text(encoding="utf-8"), 10)
        text = log.read_text(encoding="utf-8")
        assert "服务目录：" in text
        noted = text.split("服务目录：", 1)[1].splitlines()[0]
        assert os.path.realpath(noted) == os.path.realpath(app / "Contents" / "Resources" / "delegate")
        with urllib.request.urlopen("http://127.0.0.1:%d/static/delegate.css" % port, timeout=5) as r:
            served = r.read()
        assert served == (PACKAGE / "static" / "delegate.css").read_bytes()
        assert (root / "delegate.db").exists()        # the bundled schema was applied
        # V402: the app offers every pattern, so it starts its service with both P2 switches,
        # while options given to the app still reach the service (the port and --fake-cli above).
        listed = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True, text=True).stdout
        command = next(line for line in listed.splitlines()
                       if "delegate.delegate_server" in line and str(root) in line)
        assert "--enable-review" in command and "--enable-coordination" in command
        with sqlite3.connect("file:%s?mode=ro" % (root / "delegate.db"), uri=True) as db:
            assert [v for v, in db.execute("SELECT version FROM delegate_schema_versions ORDER BY version")] == [1, 2]

        proc.send_signal(signal.SIGTERM)              # the app takes its service down with it
        assert proc.wait(timeout=45) == 0
        assert wait_until(lambda: status(root) is None, 10)
        # Running it wrote nothing into the bundle, so the seal still holds.
        assert not list(app.rglob("__pycache__"))
        assert subprocess.run(["codesign", "--verify", "--strict", str(app)]).returncode == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        subprocess.run(["pkill", "-f", str(root)])    # only a service started on this test's data root
        shutil.rmtree(tmp, ignore_errors=True)


def test_v286_build_refuses_what_it_was_not_asked_for():
    before = (PROJECT / "Delegate.app" / "Contents" / "MacOS" / "Delegate").stat().st_mtime_ns \
        if (PROJECT / "Delegate.app").exists() else None
    into_project = build("--dist", str(PROJECT))
    assert into_project.returncode == 2 and "project folder" in into_project.stderr
    unknown = build("--release")
    assert unknown.returncode == 2 and "usage" in unknown.stderr
    if before is not None:                            # the development app was not rebuilt or removed
        assert (PROJECT / "Delegate.app" / "Contents" / "MacOS" / "Delegate").stat().st_mtime_ns == before
