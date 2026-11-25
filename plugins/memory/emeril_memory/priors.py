"""Stored recall inputs, computed offline so recall only looks them up.

Used by: scripts/priors.py (nightly and by consolidation), scripts/ingest.py (after a run), prefix.py (shape)
  prior    record: shape(t) x salience(t) x (0.5 + 0.5 maturity) x injection value
           chunk:  a fresh, never-retrieved gist, 0.5 x (0.5 + 0.5 x CHUNK_MATURITY) x injection value
                   of its labelled injections
  embed    non-archived records whose updated_at moved past embedded_at (passage embedding, no query prefix)
  lexicon  document frequency per lexeme over chunk and non-archived record text indexes
Archived records keep a null prior; a record written since the last refresh has none yet.
"""
import math
from datetime import timedelta

from emeril_memory import heuristics
from emeril_memory.store import days, now, parse_ts

CHUNK_MATURITY = 0.5
CHUNK_GIST = 0.5 * (0.5 + 0.5 * CHUNK_MATURITY)


def _ramp(now_, cue, ramp_days, grace_days):
    d = days(cue - now_)
    if d > ramp_days:
        return 0.0
    if d >= 0:
        return 1.0 - d / ramp_days if ramp_days else 1.0
    return 1.0 if -d <= grace_days else 0.0


def shape(rec, now_):
    p = rec["profile"]
    s = p["shape"]
    if s in ("decay", "constant"):
        return 1.0
    if s == "windowed":
        start = p.get("window_start")
        end = parse_ts(p["window_end"])
        if start and now_ < parse_ts(start):
            return 0.0
        if now_ <= end:
            return 1.0
        return p.get("floor", 0.2) * 2 ** (-days(now_ - end) / p.get("half_life_days", 60))
    if s == "until_resolved":
        return p.get("boost", 1.5) if rec["resolution"] == "open" else 1.0
    cue = parse_ts(p["cue_at"])
    ramp, grace = p.get("ramp_days", 14), p.get("grace_days", 7)
    if s == "trigger":
        return _ramp(now_, cue, ramp, grace)
    # -- cyclical: the next occurrence whose grace window has not passed
    period = p.get("period_days", 365)
    k = math.ceil((days(now_ - cue) - grace) / period)
    return max(p.get("baseline", 0.2), _ramp(now_, cue + timedelta(days=k * period), ramp, grace))


def half_life(rec):
    p = rec["profile"]
    default = 90 if rec["lifecycle"] == "temporal_fact" else 30
    return p.get("half_life_days", default) if p["shape"] == "decay" else default


def salience(rec, now_):
    a = rec["activation"] * 2 ** (-days(now_ - rec["activation_at"]) / half_life(rec))
    return 0.5 + 0.5 * min(1.0, a / 3)


def record_prior(rec, now_):
    return (shape(rec, now_) * salience(rec, now_) * (0.5 + 0.5 * rec["maturity"])
            * heuristics.injection_value(rec["injections"], rec["utilized"]))


def refresh(conn, encode):
    """Recompute priors, embed changed records, rebuild the lexicon; encode(texts) -> normalized embeddings."""
    t = now()
    rows = conn.execute(
        """SELECT id, body->'relevance_profile', lifecycle, resolution, maturity, activation_value, activation_at,
             injection_count, injection_utilized, updated_at, embedded_at,
             concat_ws(' ', body->>'description', body->>'summary', body->>'details')
           FROM records WHERE status <> 'archived'"""
    ).fetchall()
    priors, stale = [], []
    for rid, prof, lifecycle, resolution, maturity, act, act_at, inj, util, updated, embedded, text in rows:
        rec = dict(profile=prof, lifecycle=lifecycle, resolution=resolution, maturity=maturity, activation=act,
                   activation_at=act_at, injections=inj, utilized=util)
        priors.append((rid, record_prior(rec, t)))
        if embedded != updated:
            stale.append((rid, updated, text))
    with conn.transaction():
        conn.execute("UPDATE records SET prior = NULL WHERE status = 'archived' AND prior IS NOT NULL")
        conn.execute(
            """UPDATE records r SET prior = p.prior FROM unnest(%s::text[], %s::float8[]) AS p(id, prior)
               WHERE r.id = p.id""",
            ([r for r, _ in priors], [p for _, p in priors]),
        )
        if stale:
            vecs = encode([text for _, _, text in stale])
            for (rid, updated, _), v in zip(stale, vecs):
                conn.execute("UPDATE records SET embedding = %s, embedded_at = %s WHERE id = %s", (v, updated, rid))
        # -- chunks: the fresh-gist prior, then the ones with labelled injections
        conn.execute("UPDATE chunks SET prior = %s", (CHUNK_GIST * heuristics.injection_value(0, 0),))
        counts = conn.execute(
            """SELECT record_id, count(*) FILTER (WHERE label IS NOT NULL), count(*) FILTER (WHERE label = 'utilized')
               FROM injections WHERE record_id LIKE '%%#%%' GROUP BY record_id"""
        ).fetchall()
        if counts:
            conn.execute(
                """UPDATE chunks c SET prior = p.prior FROM unnest(%s::text[], %s::float8[]) AS p(key, prior)
                   WHERE c.path || '#' || c.chunk_idx = p.key""",
                ([k for k, _, _ in counts], [CHUNK_GIST * heuristics.injection_value(n, u) for _, n, u in counts]),
            )
        conn.execute("DELETE FROM lexicon")
        conn.execute(
            """INSERT INTO lexicon (lexeme, ndoc)
               SELECT word, sum(ndoc) FROM (
                 SELECT word, ndoc FROM ts_stat('SELECT tsv FROM chunks')
                 UNION ALL
                 SELECT word, ndoc FROM ts_stat('SELECT tsv FROM records WHERE status <> ''archived''')) s
               GROUP BY word"""
        )
        lexemes = conn.execute("SELECT count(*) FROM lexicon").fetchone()[0]
    return {"records": len(priors), "embedded": len(stale), "chunk_injected": len(counts), "lexemes": lexemes}
