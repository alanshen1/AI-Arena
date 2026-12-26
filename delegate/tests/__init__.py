"""Delegate's offline tests. Every engine they start refuses a status change that
TRANSITION_TABLES does not list; a service started normally only records one."""
import os

os.environ.setdefault("DELEGATE_TRANSITIONS", "enforce")
