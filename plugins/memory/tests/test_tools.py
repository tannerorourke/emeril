"""Contract test: call all six tools on the running memory service and validate every response.

  python3 -m pytest tests/test_tools.py      (cwd: the memory plugin directory; service must be running)
Tests write rows keyed by sessions and record ids prefixed 'test-' or 'm_test-'; the last test deletes them.
"""
import asyncio
import uuid

import pytest
from mcp import Client

from emily_memory import schemas
from emily_memory.store import db, profile

URL = f"http://127.0.0.1:{profile.get('memory_port')}/mcp"
SESSION = f"test-{uuid.uuid4().hex[:8]}"


def call(tool, args):
    async def go():
        async with Client(URL) as c:
            return await c.call_tool(tool, args)
    return asyncio.run(go())


def check(tool, args):
    res = call(tool, args)
    assert not res.is_error, res.content
    errors = [e.message for e in schemas.validator(f"{tool}_response").iter_errors(res.structured_content)]
    assert not errors, errors
    return res.structured_content


def test_listing_has_six_tools():
    async def go():
        async with Client(URL) as c:
            return await c.list_tools()
    assert sorted(t.name for t in asyncio.run(go()).tools) == sorted(schemas.TOOLS)


def test_open():
    out = check("memory_open", {"schema_version": 1, "session": SESSION})
    assert out["prefix"]["token_count"] <= 2500


@pytest.mark.parametrize("budget", ["0", "S", "M", "L"])
def test_recall(budget):
    out = check("memory_recall", {"schema_version": 1, "cue": "project executor checkpoints", "budget_class": budget,
                                  "session": SESSION})
    assert len(out["records"]) <= 8


def test_recall_reinjects_activation_set():
    s = f"{SESSION}-act"
    first = check("memory_recall", {"schema_version": 1, "cue": "project executor", "budget_class": "M", "session": s})
    second = check("memory_recall", {"schema_version": 1, "cue": "something else entirely", "budget_class": "M",
                                     "session": s})
    carried = [r["id"] for r in second["records"] if r["reinjected"]]
    assert carried and set(carried) <= {r["id"] for r in first["records"]}


@pytest.mark.parametrize("depth", ["summary", "gist", "chunk"])
def test_peek(depth):
    check("memory_peek", {"schema_version": 1, "path": "no/such/file.md", "depth": depth})


def record(rid, text, project=None):
    t = "2026-10-10T18:00:00Z"
    return {
        "id": rid, "schema_version": 1, "store": "semantic", "project": project, "method": "hand-written",
        "lifecycle": "durable_fact", "resolution": None, "relevance_profile": {"shape": "constant"},
        "valid_from": t, "valid_until": None, "status": "active", "maturity": 0.8,
        "activation": {"value": 0, "at": t}, "access": {"memory": 0, "total": 0, "by_surface": {}, "last": None},
        "injections": {"count": 0, "utilized": 0, "harmful": 0},
        "encoding": {"task": None, "entities": ["zebrafinch"], "session": None, "at": t},
        "provenance": {"class": "episode", "source": SESSION, "hash": "sha256:00", "depth": "gist", "perceived_at": t},
        "description": text,
    }


def test_write_roundtrip(refresh):
    rid = f"m_{SESSION}"
    out = check("memory_write", {"schema_version": 1, "record": record(rid, "Quokkas hum while stacking lanterns")})
    assert out["written"] and out["id"] == rid
    refresh()
    got = check("memory_recall", {"schema_version": 1, "cue": "quokkas stacking lanterns", "budget_class": "M",
                                  "session": f"{SESSION}-rt"})
    assert rid in [r["id"] for r in got["records"]]


def test_write_mints_id_and_rejects_bad_record():
    rec = record("x", "Narwhals file taxes quietly")
    del rec["id"]
    out = check("memory_write", {"schema_version": 1, "record": rec})
    assert out["written"] and out["id"].startswith("m_") and len(out["id"]) == 28
    bad = check("memory_write", {"schema_version": 1, "record": {**record(f"m_{SESSION}-bad", "x"), "maturity": 1.4}})
    assert not bad["written"] and any("maturity" in e for e in bad["errors"])


def test_write_versions_predecessor():
    old, new = f"m_{SESSION}-old", f"m_{SESSION}-new"
    check("memory_write", {"schema_version": 1, "record": record(old, "Ferrets prefer tea")})
    out = check("memory_write", {"schema_version": 1, "record": {
        **record(new, "Ferrets prefer coffee"), "version": {"predecessor": old, "successor": None}}})
    assert out["written"]
    with db.connect() as conn:
        status, succ = conn.execute("SELECT status, body->'version'->>'successor' FROM records WHERE id = %s",
                                    (old,)).fetchone()
    assert status == "historical" and succ == new


def test_suppress_labels_and_excludes():
    rid, s = f"m_{SESSION}", f"{SESSION}-sup"
    first = check("memory_recall", {"schema_version": 1, "cue": "quokkas stacking lanterns", "budget_class": "M",
                                    "session": s})
    assert rid in [r["id"] for r in first["records"]]
    out = check("memory_suppress", {"schema_version": 1, "ids": [rid], "mode": "intrusive", "session": s})
    assert out["suppressed"] == [rid] and out["labeled_injections"] == 1
    again = check("memory_recall", {"schema_version": 1, "cue": "quokkas stacking lanterns", "budget_class": "M",
                                    "session": s})
    assert rid not in [r["id"] for r in again["records"]]
    with db.connect() as conn:
        (label,) = conn.execute("SELECT label FROM injections WHERE session = %s AND record_id = %s", (s, rid)).fetchone()
    assert label == "intrusive"


def test_open_registers_and_close_queues():
    s = f"{SESSION}-close"
    check("memory_open", {"schema_version": 1, "session": s, "project": "proj-x"})
    with db.connect() as conn:
        assert conn.execute("SELECT project, closed FROM sessions WHERE id = %s", (s,)).fetchone() == ("proj-x", None)
    out = check("memory_close", {"schema_version": 1, "session": s})
    assert out["closed"] and out["summary_queued"]
    with db.connect() as conn:
        (closed,) = conn.execute("SELECT closed FROM sessions WHERE id = %s", (s,)).fetchone()
    assert closed is not None


def test_bad_request_is_error():
    assert call("memory_recall", {"schema_version": 1, "cue": ""}).is_error


def test_cleanup():
    with db.connect() as conn:
        for table, col in [("injections", "session"), ("suppressions", "session"), ("sessions", "id"),
                           ("episodes", "session_id"), ("provenance", "source")]:
            conn.execute(f"DELETE FROM {table} WHERE {col} LIKE %s", (f"{SESSION}%",))
        conn.execute("DELETE FROM edges WHERE src LIKE %s", (f"m_{SESSION}%",))
        conn.execute("DELETE FROM records WHERE id LIKE %s OR body->'provenance'->>'source' LIKE %s",
                     (f"m_{SESSION}%", f"{SESSION}%"))
