# Purpose: builds synthetic memory rows in a temporary schema, in the same shapes the live stores hold.
# Commands: none (imported by conftest.py)
# 16 sessions in three projects, 4 turns each, 3 to 4 injections per turn, one turn left unlabelled,
# 60 records (50 typed, 10 ingest default), a few version chains. Cues live in per-session transcripts.
import json
from datetime import datetime, timedelta, timezone

from psycopg.types.json import Jsonb

NOW = datetime(2026, 10, 10, 12, tzinfo=timezone.utc)
OFFSETS = [40, 38, 36, 34, 32, 30, 28, 26, 24, 22, 20, 19.5, 12, 9, 6, 3]
PROJECTS = ["alpha", "beta", "gamma"]
LIFECYCLES = ["durable_fact", "temporal_fact", "open_intention", "bounded_directive", "trigger_event"]
LABELS = ["utilized", "inert", "utilized", "inert", "inert", "utilized", "intrusive", "inert", "contaminating", "obstructive"]


def record(i):
    rid = f"m_fx{i:02d}"
    body = dict(
        description=f"fixture record {i} on topic {PROJECTS[i % 3]} number {i}",
        details=" ".join(["detail"] * (20 + 37 * (i % 11))) if i % 2 == 0 else None,
        relevance_profile={"shape": "constant"},
        provenance={"class": "episode", "source": f"src-{i}"}, version={"predecessor": None, "successor": None})
    if 40 <= i < 45:
        body["version"]["predecessor"] = f"m_fx{i - 10:02d}"
    if 30 <= i < 35:
        body["version"]["successor"] = f"m_fx{i + 10:02d}"
    resolution = {1: "done", 2: "abandoned"}.get(i)
    if i == 3:
        body["relevance_profile"]["snoozed_until"] = "2026-11-01T00:00:00Z"
    method = "ingest-gist-v1" if i >= 50 else "user-retype" if i == 0 else "typed-extraction-v1"
    body["method"] = method
    return rid, resolution, method, body


def populate(conn, tmp):
    for i in range(60):
        rid, resolution, method, body = record(i)
        conn.execute(
            """INSERT INTO records (id, schema_version, store, project, lifecycle, resolution, status, maturity,
                 activation_value, activation_at, valid_from, body) VALUES (%s,1,'semantic',%s,%s,%s,'active',0.5,0,%s,%s,%s)""",
            (rid, PROJECTS[i % 3], LIFECYCLES[i % 5], resolution, NOW, NOW, Jsonb(body)))
    injections, turn_at, k = [], [], 0
    for s, off in enumerate(OFFSETS):
        sid, start = f"fx-s{s:02d}", NOW - timedelta(days=off)
        path = tmp / f"{sid}.jsonl"
        lines = []
        for j in range(4):
            at = start + timedelta(minutes=10 * j)
            lines.append(dict(type="user", isSidechain=False, timestamp=(at - timedelta(seconds=3)).isoformat(),
                              message=dict(role="user", content=f"fixture prompt s{s} t{j} secretword")))
            lines.append(dict(type="user", isSidechain=False, timestamp=(at - timedelta(seconds=1)).isoformat(),
                              message=dict(role="user", content=[dict(type="tool_result", content="noise")])))
            ids = []
            for m in range(3 + (s + j) % 2):
                rid = f"m_fx{(s * 7 + j * 5 + m * 3) % 50:02d}"
                label = None if (s, j) == (1, 1) else LABELS[k % len(LABELS)]
                k += 1
                row = conn.execute(
                    "INSERT INTO injections (record_id, session, cue_hash, label, injected_at) VALUES (%s,%s,%s,%s,%s) RETURNING id",
                    (rid, sid, f"cue{s:02d}{j}", label, at)).fetchone()
                ids.append((row[0], label))
            injections.append(dict(session=sid, turn=j + 1, ids=ids, at=at, project=PROJECTS[s % 3]))
        path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
        closed = start + timedelta(hours=1)
        conn.execute(
            """INSERT INTO sessions (id, host, project, started, last_seen, closed, summary, transcript_path)
               VALUES (%s,'claude-code',%s,%s,%s,%s,%s,%s)""",
            (sid, PROJECTS[s % 3], start, closed, closed, f"fixture summary of session {s}", str(path)))
    return dict(turns=injections, now=NOW, tmp=tmp)
