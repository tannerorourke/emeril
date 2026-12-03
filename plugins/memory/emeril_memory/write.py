"""memory_write and memory_suppress.

Used by: service.py
  write     validate the record against record.schema.json (an absent id is minted first), then upsert the
            records row with its project edge and provenance row; a record naming a predecessor turns that
            record historical and links the chain. Nothing is promoted: the record lands as given.
  suppress  one suppressions row per id (re-suppressing changes the mode), and the most recent injection of
            each id in the session takes the mode as its label.
"""
import secrets
import time

from psycopg.types.json import Jsonb

from emeril_memory import recall, schemas
from emeril_memory.store import parse_ts

CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def mint_id():
    n = (int(time.time() * 1000) << 80) | secrets.randbits(80)
    return "m_" + "".join(CROCKFORD[(n >> 5 * i) & 31] for i in range(25, -1, -1))


def _errors(record):
    out = []
    for e in schemas.validator("memory_write_request").iter_errors({"schema_version": 1, "record": record}):
        path = ".".join(str(p) for p in list(e.absolute_path)[1:])
        out.append(f"{path}: {e.message}" if path else e.message)
    return out


def write(store, req):
    record = req["record"]
    if not isinstance(record, dict):
        return {"schema_version": 1, "id": "-", "written": False, "errors": ["record: not an object"]}, None
    record = {**record, "id": record.get("id") or mint_id()}
    errors = _errors(record)
    if errors:
        return {"schema_version": 1, "id": record["id"], "written": False, "errors": errors}, None
    r = record
    prov = r["provenance"]
    conn = store.conn()
    with conn.transaction():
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
    return {"schema_version": 1, "id": r["id"], "written": True, "errors": []}, None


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
    return {"schema_version": 1, "suppressed": ids, "labeled_injections": labeled}, None
