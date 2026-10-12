"""Hook tests: the /hook/<event> routes on the running service, and the hook scripts as processes.

  python3 -m pytest tests/test_hooks.py      (cwd: the memory plugin directory; service must be running)
Rows are keyed by a 'test-' session id and deleted by the last test.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

from emily_memory import summary
from emily_memory.store import PLUGIN, db, profile

HOOKS = PLUGIN / "scripts" / "hooks"
SESSION = f"test-{uuid.uuid4().hex[:8]}"
PORT = profile.get("memory_port")
LATENCY_BUDGET_S = 0.3


def route(event, body):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/hook/{event}", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)


def hook(script, event, **env):
    return subprocess.run([sys.executable, str(HOOKS / script)], input=json.dumps(event), capture_output=True,
                          text=True, env={**os.environ, **env})


def row(sql, *params):
    with db.connect() as conn:
        return conn.execute(sql, params).fetchone()


def test_session_start_registers_and_prints_prefix():
    out = route("session_start", {"session": SESSION, "project": "proj-h"})
    assert out["text"].startswith("Emily memory prefix") and "Last consolidation" in out["text"]
    assert row("SELECT host, project, closed FROM sessions WHERE id = %s", SESSION) == ("claude-code", "proj-h", None)


def test_prompt_recalls_stop_marks_candidate_and_rearms(refresh):
    rec = {"schema_version": 1, "record": {
        "id": f"m_{SESSION}", "schema_version": 1, "store": "semantic", "project": None, "method": "hand-written",
        "lifecycle": "durable_fact", "resolution": None, "relevance_profile": {"shape": "constant"},
        "valid_from": "2026-10-10T18:00:00Z", "valid_until": None, "status": "active", "maturity": 0.8,
        "activation": {"value": 0, "at": "2026-10-10T18:00:00Z"},
        "access": {"memory": 0, "total": 0, "by_surface": {}, "last": None},
        "injections": {"count": 0, "utilized": 0, "harmful": 0},
        "encoding": {"task": None, "entities": ["pelicans"], "session": None, "at": "2026-10-10T18:00:00Z"},
        "provenance": {"class": "episode", "source": SESSION, "hash": "sha256:00", "depth": "gist",
                       "perceived_at": "2026-10-10T18:00:00Z"},
        "description": "Pelicans catalogue thimbles on Tuesdays"}}
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/mcp", json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "memory_write", "arguments": rec}}).encode(),
        {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    assert json.load(urllib.request.urlopen(req))["result"]["structuredContent"]["written"]
    # -- no prior until a refresh: the record stays out of recall
    assert f"[m_{SESSION}]" not in route("prompt", {"session": SESSION, "prompt": "pelicans thimbles tuesdays"})["text"]
    refresh()
    out = route("prompt", {"session": SESSION, "prompt": "pelicans thimbles tuesdays"})
    assert f"[m_{SESSION}]" in out["text"]
    (n,) = row("SELECT count(*) FROM injections WHERE session = %s", SESSION)
    assert n >= 1
    assert route("stop", {"session": SESSION, "last_assistant_message": "Noted: pelicans catalogue thimbles."})[
        "candidates"] >= 1
    (cand,) = row("SELECT count(*) FROM injections WHERE session = %s AND candidate", SESSION)
    assert cand >= 1
    (due,) = row("SELECT summary_due IS NOT NULL FROM sessions WHERE id = %s", SESSION)
    assert due


def test_long_prompt_recalls_within_budget():
    """A 50k-character prompt costs what a short one does: the cue is cut, every leg is an index lookup."""
    text = "".join(f.read_text() for f in sorted((PLUGIN / "emily_memory").glob("*.py")))
    prompt = (text * (1 + 50_000 // len(text)))[:50_000]
    times = []
    for _ in range(5):
        t0 = time.perf_counter()
        route("prompt", {"session": SESSION, "prompt": prompt})
        times.append(time.perf_counter() - t0)
    assert sorted(times)[2] < LATENCY_BUDGET_S, times


def test_empty_prompt_recalls_nothing():
    assert route("prompt", {"session": SESSION, "prompt": "  "}) == {"text": ""}


def test_read_logs_access_total():
    rec_id = f"m_{SESSION}-file"
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO records (id, schema_version, store, lifecycle, status, maturity, activation_value,
                 activation_at, valid_from, body)
               VALUES (%s, 1, 'semantic', 'durable_fact', 'active', 0.5, 0, now(), now(), %s::jsonb)""",
            (rec_id, json.dumps({"provenance": {"class": "corpus", "source": f"{SESSION}/note.md"},
                                 "access": {"memory": 0, "total": 0, "by_surface": {}, "last": None}})))
    assert route("read", {"session": SESSION, "path": f"{SESSION}/note.md"}) == {"records": 1}
    assert row("SELECT access_total, body->'access'->>'total' FROM records WHERE id = %s", rec_id) == (1, "1")


def test_close_route_queues_summary_and_missing_transcript_clears_it(store):
    """The service's runner drains one shared queue, so the settle runs here rather than waiting behind it."""
    path = f"/nonexistent/{SESSION}.jsonl"
    route("close", {"session": SESSION, "transcript_path": path})
    closed, due = row("SELECT closed IS NOT NULL, summary_due FROM sessions WHERE id = %s", SESSION)
    assert closed and due is not None
    summary.summarize(store, SESSION, path, due, None)
    assert row("SELECT summary, summary_due FROM sessions WHERE id = %s", SESSION) == (None, None)


def test_scripts_exit_silently_when_headless():
    ev = {"session_id": SESSION, "cwd": str(Path.cwd()), "transcript_path": "x", "prompt": "hi"}
    for script in ["session_start.py", "user_prompt.py", "stop.py", "session_end.py"]:
        done = hook(script, ev, EMILY_HEADLESS="1")
        assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert row("SELECT count(*) FROM sessions WHERE id = %s", SESSION) == (1,)


def test_scripts_exit_silently_when_service_down():
    ev = {"session_id": SESSION, "cwd": str(Path.cwd()), "transcript_path": "x", "prompt": "hi",
          "last_assistant_message": "m", "tool_input": {"file_path": "/x"}}
    profile_file = Path(os.environ.get("TMPDIR", "/tmp")) / f"{SESSION}-profile.json"
    profile_file.write_text(json.dumps({"memory_port": 1}))
    try:
        for script in ["session_start.py", "user_prompt.py", "post_read.py", "stop.py", "session_end.py"]:
            done = hook(script, ev, EMILY_PROFILE=str(profile_file))
            assert (done.returncode, done.stdout, done.stderr) == (0, "", ""), script
    finally:
        profile_file.unlink()


def test_cleanup():
    with db.connect() as conn:
        for table, col in [("injections", "session"), ("sessions", "id"), ("episodes", "session_id"),
                           ("provenance", "source")]:
            conn.execute(f"DELETE FROM {table} WHERE {col} LIKE %s", (f"{SESSION}%",))
        conn.execute("DELETE FROM edges WHERE src LIKE %s", (f"m_{SESSION}%",))
        conn.execute("DELETE FROM records WHERE id LIKE %s", (f"m_{SESSION}%",))
