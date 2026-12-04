"""Shared by the memory hooks: headless guard, stdin event, the service call, the project name.

Used by: session_start.py, user_prompt.py, post_read.py, stop.py, session_end.py (stdlib only)
A hook never fails a session: an unreachable service ends the hook silently, except session_start,
which prints one down line (an unreadable profile counts as down). Each successful call stamps its time in <memory_dir>/last_call.
A successful session start also caches its core and open-loops groups in <memory_dir>/core.cache (a JSON object
keyed by project); a failed one prints them back with their age, then the path of <memory_dir>/inbox.md, where a
save is appended.
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

EXAMPLE = Path(__file__).resolve().parents[2] / "profile.example.json"
DEFAULT_MEMORY_DIR = "~/.claude/emeril/memory"
PROFILE = "~/.claude/emeril/profile.json"
STAMP = "last_call"
CACHE = "core.cache"
INBOX = "inbox.md"
GROUPS = re.compile(r"<(core|open-loops)>.*?</\1>", re.S)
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


def memory_dir():
    return Path(os.path.expandvars(os.path.expanduser(profile().get("memory_dir", DEFAULT_MEMORY_DIR))))


def stamp_path():
    return memory_dir() / STAMP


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


def save_core(project_name, text):
    # -- the core and open-loops groups of a c1 prefix; a prefix without them leaves the cache as it was
    groups = [m.group(0) for m in GROUPS.finditer(text)]
    if not groups:
        return
    try:
        path = memory_dir() / CACHE
        try:
            cache = json.loads(path.read_text())
        except (OSError, ValueError):
            cache = {}
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        cache[project_name] = {"at": at, "text": "\n".join(groups)}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cache))
    except (OSError, ValueError, AttributeError):
        pass


def age(then):
    secs = int((datetime.now(timezone.utc) - datetime.fromisoformat(then)).total_seconds())
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if secs >= size:
            n = secs // size
            return f"{n} {unit}{'s' if n != 1 else ''}"
    return "under a minute"


def down_lines(failure, project_name):
    # -- the down line, the cached groups under their age, then the spool; an unreadable profile gets the first alone
    lines = [down_line(failure)]
    if failure == "profile":
        return lines
    try:
        entry = json.loads((memory_dir() / CACHE).read_text()).get(project_name)
        if entry:
            lines += [f"Last known standing rules, cached {age(entry['at'])} ago:", entry["text"]]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    lines.append(f"To save a memory while the service is down, append a line to {memory_dir() / INBOX}, "
                 "one per line as: kind | asserted_by | text. Emeril ingests it when it returns.")
    return lines


def project(cwd):
    # -- the enclosing repo's name, else the directory's
    p = Path(cwd).resolve()
    return next((d.name for d in [p, *p.parents] if (d / ".git").exists()), p.name)
