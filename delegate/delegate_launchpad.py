"""Controlled launcher for one invocation (spec §8.4 launch arbitration).

Run as a plain script, standard library only:

    python3 -B delegate_launchpad.py <call_dir>

It takes ``launcher.lock``, writes ``identity.json`` and then waits for one
byte on stdin. Only the byte ``G`` lets the target program start. The service
commits ``started`` to its ledger before it sends that byte, so the target
can never run without being counted.
"""
import ctypes
import ctypes.util
import fcntl
import json
import os
import sys
import time


def _host_boot_id():
    if sys.platform == "darwin":
        try:
            libc = ctypes.CDLL(ctypes.util.find_library("c"))
            buf = ctypes.create_string_buffer(64)
            size = ctypes.c_size_t(64)
            if libc.sysctlbyname(b"kern.bootsessionuuid", buf, ctypes.byref(size), None, 0) == 0:
                return buf.value.decode("ascii", "ignore").strip()
        except OSError:
            pass
    try:
        return open("/proc/sys/kernel/random/boot_id").read().strip()
    except OSError:
        return ""


def main():
    call_dir = sys.argv[1]
    fd = os.open(os.path.join(call_dir, "launcher.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.set_inheritable(fd, True)            # the lock stays held while the target runs
    identity = {"pid": os.getpid(), "pgid": os.getpgid(0), "started": time.time(),
                "host_boot_id": _host_boot_id()}
    tmp = os.path.join(call_dir, "identity.json.tmp")
    with open(tmp, "w") as f:
        json.dump(identity, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, os.path.join(call_dir, "identity.json"))
    if sys.stdin.buffer.read(1) != b"G":
        return 3                             # never released: the target did not exec
    with open(os.path.join(call_dir, "argv.json")) as f:
        argv = json.load(f)
    prompt = os.open(os.path.join(call_dir, "prompt.txt"), os.O_RDONLY)
    os.dup2(prompt, 0)
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    sys.exit(main())
