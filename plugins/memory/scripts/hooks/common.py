"""Shared by the memory hooks: headless guard, stdin event, the service call, the project name.

Used by: session_start.py, user_prompt.py, post_read.py, stop.py, session_end.py (stdlib only)
A hook never fails a session: an unreachable service ends the hook silently.
"""
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_PORT = 8765
PROFILE = "~/.claude/emeril/profile.json"


def start():
    """Exit at once under the headless marker; otherwise the hook's stdin event."""
    if os.environ.get("EMERIL_HEADLESS"):
        sys.exit(0)
    return json.load(sys.stdin)


def port():
    profile = Path(os.path.expanduser(os.environ.get("EMERIL_PROFILE") or PROFILE))
    return json.loads(profile.read_text()).get("memory_port", DEFAULT_PORT) if profile.is_file() else DEFAULT_PORT


def post(route, body, timeout):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port()}/hook/{route}", json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        return None


def project(cwd):
    """Name of the repo containing cwd, else the directory's own name."""
    p = Path(cwd).resolve()
    return next((d.name for d in [p, *p.parents] if (d / ".git").exists()), p.name)
