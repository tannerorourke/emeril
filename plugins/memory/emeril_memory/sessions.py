"""The sessions register and the per-turn bookkeeping the hooks drive.

Used by: service.py (memory_open, memory_close), hooks.py (hook routes), summary.py (WAKE)
  open_session  memory_open: register, then the prefix
  register   upsert by id: open or reopen, heartbeat last_seen, keep the first host
  rearm      Stop: heartbeat and push summary_due to now + summary_delay_minutes
  summarize_now  PreCompact: queue the summary at once, before the transcript is compacted
  close      mark closed and queue the summary a few seconds out (the transcript is written asynchronously)
  candidates mark this turn's injections whose record text overlaps the reply (lexical heuristic; the
             nightly judge replaces it)
  log_read   a full Read of a corpus path adds one to access.total on records with that provenance source
"""
import re
import threading

from emeril_memory import peek, prefix

CLOSE_DELAY_SECONDS = 3
WAKE = threading.Event()
WORD = re.compile(r"[a-z0-9]{4,}")
OVERLAP_MIN_SHARED = 2
OVERLAP_MIN_FRACTION = 0.4


def register(store, session, host, project=None, transcript_path=None):
    store.conn().execute(
        """INSERT INTO sessions (id, host, project, transcript_path) VALUES (%s,%s,%s,%s)
           ON CONFLICT (id) DO UPDATE SET last_seen = now(), closed = NULL,
             project = coalesce(excluded.project, sessions.project),
             transcript_path = coalesce(excluded.transcript_path, sessions.transcript_path)""",
        (session, host, project, transcript_path),
    )


def open_session(store, req):
    # -- the tool path: a hook that registered first keeps its host
    register(store, req["session"], "mcp", req.get("project"))
    return prefix.memory_open(store, req)


def rearm(store, session, transcript_path=None):
    store.conn().execute(
        """UPDATE sessions SET last_seen = now(), summary_due = now() + make_interval(mins => %s),
             transcript_path = coalesce(%s, transcript_path) WHERE id = %s""",
        (store.prof["summary_delay_minutes"], transcript_path, session),
    )


def summarize_now(store, session, transcript_path=None):
    rows = store.q(
        """UPDATE sessions SET last_seen = now(), summary_due = now(),
             transcript_path = coalesce(%s, transcript_path) WHERE id = %s RETURNING id""",
        (transcript_path, session),
    )
    WAKE.set()
    return bool(rows)


def close(store, req):
    rows = store.q(
        """UPDATE sessions SET closed = now(), last_seen = now(), summary_due = now() + make_interval(secs => %s),
             transcript_path = coalesce(%s, transcript_path) WHERE id = %s RETURNING id""",
        (CLOSE_DELAY_SECONDS, req.get("transcript_path"), req["session"]),
    )
    WAKE.set()
    queued = bool(rows)
    return {"schema_version": 1, "session": req["session"], "closed": queued, "summary_queued": queued}, None


def candidates(store, session, reply):
    reply_words = set(WORD.findall(reply.lower()))
    rows = store.q(
        """SELECT i.id, r.body->>'description', r.body->'encoding'->'entities'
           FROM injections i JOIN records r ON r.id = i.record_id
           WHERE i.session = %s AND NOT i.candidate AND i.label IS NULL
             AND i.injected_at >= (SELECT last_seen FROM sessions WHERE id = %s)""",
        (session, session),
    )
    hit = []
    for iid, desc, entities in rows:
        words = set(WORD.findall(" ".join([desc, *entities]).lower()))
        shared = len(words & reply_words)
        if words and shared >= min(OVERLAP_MIN_SHARED, len(words)) and shared / len(words) >= OVERLAP_MIN_FRACTION:
            hit.append(iid)
    if hit:
        store.conn().execute("UPDATE injections SET candidate = true WHERE id = ANY(%s)", (hit,))
    return len(hit)


def log_read(store, path):
    rel = peek.corpus_path(store, path)
    rows = store.q(
        """UPDATE records SET access_total = access_total + 1, access_last = now(),
             body = jsonb_set(jsonb_set(body, '{access,total}', to_jsonb(access_total + 1)), '{access,last}',
               to_jsonb(to_char(now() AT TIME ZONE 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')))
           WHERE body->'provenance'->>'class' = 'corpus' AND body->'provenance'->>'source' = %s
             AND status <> 'archived' RETURNING id""",
        (rel,),
    )
    return len(rows)
