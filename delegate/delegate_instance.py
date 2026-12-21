"""Data root ownership and single-instance lock (spec §5.1, §9.0, §11.1).

The scheduler takes a non-blocking exclusive OS lock on
``<data root>/delegate.lock`` before migration, cleanup or recovery. An
instance that fails to get it must not touch the database.
"""
import fcntl
import json
import os
import secrets
import time
from pathlib import Path

# Runtime files of the Compare system. A Delegate data root must never be
# the same directory as, or sit inside, a Compare runtime directory.
COMPARE_MARKERS = ("arena.db", "arena_config.json")


class InstanceError(Exception):
    """Base class. ``code`` is a stable machine-readable reason."""

    code = "INSTANCE_ERROR"


class DataRootOverlap(InstanceError):
    code = "DATA_ROOT_OVERLAP"


class OwnerMismatch(InstanceError):
    code = "OWNER_MISMATCH"


class InstanceLocked(InstanceError):
    code = "INSTANCE_LOCKED"


class InstanceCorrupt(InstanceError):
    code = "INSTANCE_CORRUPT"


def write_private(path, text):
    """Replace ``path`` with ``text`` (mode 0600) so that a crash or power loss leaves
    either the old file or the new one, never an empty one: write beside it, sync,
    then rename."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _has_compare_marker(directory: Path) -> bool:
    return any((directory / name).exists() for name in COMPARE_MARKERS)


class DataRoot:
    """A dedicated directory that serves exactly one local user."""

    def __init__(self, path):
        self.path = Path(path).expanduser().resolve()
        self.lock_path = self.path / "delegate.lock"
        self.db_path = self.path / "delegate.db"
        self.config_path = self.path / "delegate_config.json"
        self.identity_path = self.path / "instance.json"
        self.control_path = self.path / "control.sock"
        self._lock_fd = None
        self.identity = None

    # -- validation ---------------------------------------------------
    def check_not_compare(self):
        for directory in (self.path, *self.path.parents):
            if _has_compare_marker(directory):
                raise DataRootOverlap(
                    "data root overlaps a Compare runtime directory: %s" % directory)

    def prepare(self):
        """Create the directory if needed. Makes no change to an existing db."""
        self.check_not_compare()
        self.path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.path, 0o700)

    # -- single instance lock ----------------------------------------
    def acquire_lock(self):
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise InstanceLocked("another Delegate instance holds %s" % self.lock_path)
        self._lock_fd = fd

    def release_lock(self):
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(self._lock_fd)
                self._lock_fd = None

    @property
    def locked(self):
        return self._lock_fd is not None

    # -- owner binding (call only while holding the lock) --------------
    def bind_owner(self):
        """Bind the data root to the OS user on first use, verify afterwards.

        The stable ``actor`` comes from here, never from a request body.
        """
        assert self.locked, "owner binding requires the instance lock"
        uid = os.getuid()
        if self.identity_path.exists():
            try:
                identity = json.loads(self.identity_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                identity = None
            if not isinstance(identity, dict):
                # Who owns this data root can no longer be told. Never guess and never
                # rewrite it here: the service stays blocked until a person has looked.
                raise InstanceCorrupt("%s cannot be read as an owner record" % self.identity_path)
            if identity.get("owner_uid") != uid:
                raise OwnerMismatch("data root belongs to another user")
        else:
            identity = {
                "owner_uid": uid,
                "instance_id": secrets.token_hex(16),
                "created_at": time.time(),
            }
            write_private(self.identity_path, json.dumps(identity))
        self.identity = identity
        return identity


def new_boot_id():
    """Service start identifier. Sessions and event ids are bound to it."""
    return "b" + secrets.token_hex(6)
