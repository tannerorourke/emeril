"""memory_write and memory_suppress.

Used by: service.py
  write     a full record is validated against record.schema.json (an absent id is minted first) and lands as
            given. A note (the short form) is filled into a record: kind sets the lifecycle and its default
            profile, a user-asserted directive or fact is always loaded (constant profile, maturity 1.0), and
            the record is embedded and its prior stored inside the call, so the next recall can reach it.
            Either form upserts the records row with its project edge and provenance row; a record naming a
            predecessor turns that record historical and links the chain.
  drain_inbox  the service's spool, <memory_dir>/inbox.md, one 'kind | asserted_by | text' per line, written
            through the short form at start; the drained file is renamed inbox.md.drained-<epoch seconds>.
  suppress  one suppressions row per id (re-suppressing changes the mode), and the most recent injection of
            each id in the session takes the mode as its label. outdated and wrong also close a stored
            record for good: outdated sets valid_until and status historical, wrong sets status archived and
            drops the prior. A chunk's key ('path#idx') is dropped for the session only.
"""
import hashlib
import secrets
import time
from datetime import date
from pathlib import Path

from psycopg.types.json import Jsonb

from emeril_memory import priors, recall, schemas
from emeril_memory.store import iso, now, parse_ts

CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
LIFECYCLE = {"fact": "durable_fact", "temporal": "temporal_fact", "directive": "bounded_directive",
             "intention": "open_intention"}
METHOD = "note-v1"


def mint_id():
    n = (int(time.time() * 1000) << 80) | secrets.randbits(80)
    return "m_" + "".join(CROCKFORD[(n >> 5 * i) & 31] for i in range(25, -1, -1))


def _errors(record):
    out = []
    for e in schemas.validator("memory_write_request").iter_errors({"schema_version": 1, "record": record}):
        path = ".".join(str(p) for p in list(e.absolute_path)[1:])
        out.append(f"{path}: {e.message}" if path else e.message)
    return out


def _profile(note, t, until):
    kind = note["kind"]
    if kind == "intention":
        return {"shape": "until_resolved", "boost": 1.5, "stale_after_days": 90}
    if kind == "fact":
        return {"shape": "constant"}
    if until:
        return {"shape": "windowed", "window_start": iso(t), "window_end": until}
    return {"shape": "decay", "half_life_days": 90 if kind == "temporal" else 30}


def note_record(note, t):
    """The record a note becomes. An always-loaded save keeps the constant profile, so an end date only sets valid_until."""
    kind, user = note["kind"], note["asserted_by"] == "user"
    until = None
    if note.get("until"):
        until = f"{date.fromisoformat(note['until']).isoformat()}T23:59:59Z"
    always = user and kind in ("directive", "fact")
    rid = mint_id()
    r = {
        "id": rid, "schema_version": 1, "store": "procedural" if kind == "directive" else "semantic",
        "project": note.get("scope"), "method": METHOD, "lifecycle": LIFECYCLE[kind],
        "relevance_profile": {"shape": "constant"} if always else _profile(note, t, until),
        "valid_from": iso(t), "valid_until": until, "status": "active", "maturity": 1.0 if always else 0.5,
        "activation": {"value": 0.0, "at": iso(t)},
        "access": {"memory": 0, "total": 0, "by_surface": {}, "last": None},
        "injections": {"count": 0, "utilized": 0, "harmful": 0},
        "encoding": {"task": None, "entities": [], "session": None, "at": iso(t)},
        "provenance": {"class": "episode", "source": f"note:{rid}",
                       "hash": "sha256:" + hashlib.sha256(note["text"].encode()).hexdigest(),
                       "asserted_by": note["asserted_by"], "depth": "gist", "perceived_at": iso(t)},
        "description": note["text"],
    }
    if kind == "intention":
        r["resolution"] = "open"
    if note.get("why"):
        r["details"] = note["why"]
    if note.get("evidence"):
        r["provenance"]["evidence"] = note["evidence"]
    if note.get("replaces"):
        r["version"] = {"predecessor": note["replaces"], "successor": None}
    if note.get("sensitive"):
        r["sensitive"] = True
    return r


def write(store, req):
    note = req.get("note")
    t = now()
    if note is not None:
        try:
            record = note_record(note, t)
        except ValueError:
            return {"schema_version": 1, "id": "-", "written": False,
                    "errors": ["note.until: not a date (YYYY-MM-DD)"]}, None
    else:
        record = req["record"]
    if not isinstance(record, dict):
        return {"schema_version": 1, "id": "-", "written": False, "errors": ["record: not an object"]}, None
    record = {**record, "id": record.get("id") or mint_id()}
    return save(store, record, t, embed=note is not None), None


def save(store, record, t, embed):
    """Validate a record and store it. With embed, its vector and prior are stored inside the call."""
    errors = _errors(record)
    pred = (record.get("version") or {}).get("predecessor")
    if not errors and embed and pred and not store.q("SELECT 1 FROM records WHERE id = %s", (pred,)):
        errors = [f"note.replaces: no record {pred}"]
    if errors:
        return {"schema_version": 1, "id": record["id"], "written": False, "errors": errors}
    r = record
    vec = store.embed_passages([" ".join(filter(None, (r["description"], r.get("summary"), r.get("details"))))])[0] \
        if embed else None
    conn = store.conn()
    with conn.transaction():
        _put(conn, r)
        if vec is not None:
            # -- embedded_at equal to updated_at marks the vector current, so the nightly refresh leaves it alone
            prior = priors.record_prior(
                dict(profile=r["relevance_profile"], lifecycle=r["lifecycle"], resolution=r.get("resolution"),
                     maturity=r["maturity"], activation=0.0, activation_at=t, injections=0, utilized=0), t)
            conn.execute("UPDATE records SET embedding = %s, embedded_at = updated_at, prior = %s WHERE id = %s",
                         (vec, prior, r["id"]))
    return {"schema_version": 1, "id": r["id"], "written": True, "errors": []}


def _put(conn, r):
    prov = r["provenance"]
    conn.execute(
        """INSERT INTO records (id, schema_version, store, project, lifecycle, resolution, status, maturity,
             activation_value, activation_at, access_memory, access_total, access_last, injection_count,
             injection_utilized, injection_harmful, valid_from, valid_until, body)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (id) DO UPDATE SET schema_version = excluded.schema_version, store = excluded.store,
             project = excluded.project, lifecycle = excluded.lifecycle, resolution = excluded.resolution,
             status = excluded.status, maturity = excluded.maturity,
             activation_value = excluded.activation_value, activation_at = excluded.activation_at,
             access_memory = excluded.access_memory, access_total = excluded.access_total,
             access_last = excluded.access_last, injection_count = excluded.injection_count,
             injection_utilized = excluded.injection_utilized, injection_harmful = excluded.injection_harmful,
             valid_from = excluded.valid_from, valid_until = excluded.valid_until, body = excluded.body,
             updated_at = now()""",
        (r["id"], r["schema_version"], r["store"], r["project"], r["lifecycle"], r.get("resolution"),
         r["status"], r["maturity"], r["activation"]["value"], parse_ts(r["activation"]["at"]),
         r["access"]["memory"], r["access"]["total"],
         parse_ts(r["access"]["last"]) if r["access"]["last"] else None,
         r["injections"]["count"], r["injections"]["utilized"], r["injections"]["harmful"],
         parse_ts(r["valid_from"]), parse_ts(r["valid_until"]) if r["valid_until"] else None, Jsonb(r)),
    )
    conn.execute("DELETE FROM edges WHERE src = %s AND kind = 'project'", (r["id"],))
    if r["project"]:
        conn.execute("INSERT INTO edges (src, dst, kind) VALUES (%s,%s,'project')", (r["id"], r["project"]))
    conn.execute(
        """INSERT INTO provenance (class, source, hash, asserted_by) VALUES (%s,%s,%s,%s)
           ON CONFLICT (class, source) DO UPDATE SET last_seen = now(), asserted_by = excluded.asserted_by""",
        (prov["class"], prov["source"], prov["hash"], prov["asserted_by"]),
    )
    pred = (r.get("version") or {}).get("predecessor")
    if pred:
        conn.execute(
            """UPDATE records SET status = 'historical', valid_until = coalesce(valid_until, %s),
                 body = jsonb_set(jsonb_set(body, '{status}', '"historical"'), '{version}',
                   coalesce(body->'version', '{"predecessor": null}'::jsonb) || jsonb_build_object('successor', %s::text)),
                 updated_at = now()
               WHERE id = %s""",
            (parse_ts(r["valid_from"]), r["id"], pred),
        )


def drain_inbox(store, path):
    """Write each 'kind | asserted_by | text' line of the spool through the short form, then rename the file.

    Returns the count written; a line that is refused is logged and stays in the renamed file.
    """
    path = Path(path)
    if not path.is_file():
        return 0
    n = 0
    for line in path.read_text().splitlines():
        parts = [p.strip() for p in line.split("|", 2)]
        if len(parts) < 3 or not parts[2]:
            continue
        kind, who, text = parts
        out, _ = write(store, {"note": {"kind": kind, "asserted_by": who, "text": text}})
        if out["written"]:
            n += 1
        else:
            print(f"inbox line not written ({'; '.join(out['errors'])}): {line}", flush=True)
    path.rename(path.with_name(f"{path.name}.drained-{int(time.time())}"))
    return n


def suppress(store, req):
    session = req.get("session") or recall.UNSCOPED
    ids, mode = req["ids"], req["mode"]
    conn = store.conn()
    with conn.transaction():
        for rid in ids:
            conn.execute(
                """INSERT INTO suppressions (session, record_id, mode) VALUES (%s,%s,%s)
                   ON CONFLICT (session, record_id) DO UPDATE SET mode = excluded.mode""",
                (session, rid, mode),
            )
        labeled = conn.execute(
            """UPDATE injections SET label = %s WHERE id IN
                 (SELECT max(id) FROM injections WHERE session = %s AND record_id = ANY(%s) GROUP BY record_id)""",
            (mode, session, ids),
        ).rowcount
        # -- a chunk's key has no record to close; it stays a session-only drop
        stored = [i for i in ids if "#" not in i]
        if mode == "outdated" and stored:
            t = now()
            conn.execute(
                """UPDATE records SET status = 'historical', valid_until = %s, updated_at = now(),
                     body = jsonb_set(jsonb_set(body, '{status}', '"historical"'), '{valid_until}', to_jsonb(%s::text))
                   WHERE id = ANY(%s) AND status = 'active'""",
                (t, iso(t), stored),
            )
        elif mode == "wrong" and stored:
            conn.execute(
                """UPDATE records SET status = 'archived', prior = NULL, updated_at = now(),
                     body = jsonb_set(body, '{status}', '"archived"')
                   WHERE id = ANY(%s) AND status <> 'archived'""",
                (stored,),
            )
    return {"schema_version": 1, "suppressed": ids, "labeled_injections": labeled}, None
