"""Local launcher: confirm login requests over the protected channel.

Stands in for the native confirmation window until one exists. It talks to
the service only through the Unix socket inside the data root, holds no
business data and never sees a session token.

    python3 -m delegate.delegate_launcher --data-root DIR status
    python3 -m delegate.delegate_launcher --data-root DIR pending
    python3 -m delegate.delegate_launcher --data-root DIR approve 123456
    python3 -m delegate.delegate_launcher --data-root DIR deny 123456
    python3 -m delegate.delegate_launcher --data-root DIR store-token claude

``store-token`` asks for a token without echoing it and saves it with mode 0600
under ``<data root>/credentials/``. The token is never printed or logged, and
this command does not need a running service.
"""
import argparse
import os
import sys

from .delegate_server import control_call, default_data_root
from .delegate_instance import DataRoot, write_private

TOKEN_TOOLS = ("claude",)


def store_token(root, tool):
    import getpass
    if tool not in TOKEN_TOOLS:
        print("no token store for %r" % tool, file=sys.stderr)
        return 2
    token = getpass.getpass("Paste the %s token (input is hidden): " % tool).strip()
    if len(token) < 20 or any(c.isspace() for c in token):
        print("that does not look like a token; nothing was saved", file=sys.stderr)
        return 1
    data_root = DataRoot(root)
    data_root.prepare()
    folder = data_root.path / "credentials"
    folder.mkdir(mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    path = folder / (tool + ".token")
    write_private(path, token)              # never a half-written or empty token after a crash
    print("saved %d characters to %s (mode 0600)" % (len(token), path))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="AI Arena Delegate launcher")
    parser.add_argument("--data-root", default=os.environ.get("DELEGATE_DATA_ROOT"))
    parser.add_argument("op", choices=("status", "pending", "approve", "deny", "store-token"))
    parser.add_argument("request_id", nargs="?")
    args = parser.parse_args(argv)
    root = args.data_root or default_data_root()
    if args.op == "store-token":
        if not args.request_id:
            parser.error("store-token needs a tool name, e.g. claude")
        return store_token(root, args.request_id)
    message = {"op": args.op}
    if args.op in ("approve", "deny"):
        if not args.request_id:
            parser.error("%s needs the request number shown on the page" % args.op)
        message["id"] = args.request_id
    try:
        reply = control_call(root, message)
    except OSError:
        print("no running Delegate instance for this data root", file=sys.stderr)
        return 2
    if args.op == "pending":
        for item in reply.get("pending", []):
            print("%s  from %s  for: %s  (%ss left)" % (
                item["request_id"], item["origin"], item["purpose"], item["expires_in"]))
        if not reply.get("pending"):
            print("no pending login requests")
    else:
        print(reply)
    return 0 if reply.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
