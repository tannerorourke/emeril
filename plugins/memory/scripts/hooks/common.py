"""Shared by the memory hooks: headless guard, stdin event, the service call, the project name.

Used by: session_start.py, user_prompt.py, post_read.py, stop.py, session_end.py (stdlib only)
A hook never fails a session: an unreachable service ends the hook silently, except session_start,
which prints one down line (an unreadable profile counts as down). Each successful call stamps its time in <memory_dir>/last_call.
"""
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

EXAMPLE = Path(__file__).resolve().parents[2] / "profile.example.json"
DEFAULT_MEMORY_DIR = "~/.claude/emeril/memory"
PROFILE = "~/.claude/emeril/profile.json"
STAMP = "last_call"
DOWN = {"service": "the service did not answer", "store": "the store did not answer"}


def start():
    # -- headless sessions skip every hook
    if os.environ.get("EMERIL_HEADLESS"):
        sys.exit(0)
    return json.load(sys.stdin)


def profile():
    # -- the real copy overlaid on the shipped example, as emeril_profile does
    path = Path(os.path.expanduser(os.environ.get("EMERIL_PROFILE") or PROFILE))
    real = json.loads(path.read_text()) if path.is_file() else {}
    merged = json.loads(EXAMPLE.read_text())
    if not isinstance(merged, dict) or not isinstance(real, dict) or not isinstance(merged.get("engine_url"), str):
        raise ValueError("profile is not an object with an engine_url")
    return merged | real


def engine_url():
    url = profile()["engine_url"]
    if not isinstance(url, str):
        raise ValueError("engine_url is not a string")
    return url.rstrip("/")


def stamp_path():
    return Path(os.path.expandvars(os.path.expanduser(profile().get("memory_dir", DEFAULT_MEMORY_DIR)))) / STAMP


def last_call():
    try:
        return stamp_path().read_text().strip() or None
    except OSError:
        return None


def record_call():
    path = stamp_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(datetime.now(timezone.utc).isoformat(timespec="seconds"))
    except OSError:
        pass


def call(route, body, timeout):
    # -- failure: None, "profile" (unreadable), "service" (no answer), "store" (answered 503)
    try:
        url = f"{engine_url()}/hook/{route}"
    except (OSError, ValueError):
        return None, "profile"
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out = json.load(resp)
    except urllib.error.HTTPError as e:
        return None, "store" if e.code == 503 else "service"
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        return None, "service"
    record_call()
    return out, None


def post(route, body, timeout):
    return call(route, body, timeout)[0]


def down_line(failure):
    if failure == "profile":
        return "Emeril memory is down: the profile could not be read."
    return f"Emeril memory is down: {DOWN[failure]}. Last successful call: {last_call() or 'never'}."


def project(cwd):
    # -- the enclosing repo's name, else the directory's
    p = Path(cwd).resolve()
    return next((d.name for d in [p, *p.parents] if (d / ".git").exists()), p.name)
