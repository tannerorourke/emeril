"""memory_recall: cue to a budgeted block of at most 8 records, each logged as an injection.

Used by: service.py (memory_recall), scripts/eval.py (rank only, no writes)
Pipeline
  cue      request cue plus the session prefix's active tasks and entities, embedded once
  legs     dense top 40 (chunks via hnsw, records via cached gist vectors), lexical top 40 (tsvector,
           OR of the cue's lexemes), graph: one hop over edges from the top 10 seeds, capped at 40;
           a project argument puts that project's records at the head of the graph leg
  exclude  suppression set, archived records, historical records closed over a day ago unless the cue is temporal
  fuse     reciprocal rank fusion (k 60) divided by the best fused score
  score    hybrid x shape(t) x salience(A) x (0.5 + 0.5 maturity) x (utilized + 1) / (injections + 2)
  select   activation set first, unscored; then greedy by score to the budget class, floor 0.15, at most 8
With profile key models_sidecar true the budget class comes from the sidecar /gate and the injection values
from /score (sidecar.py); both fall back to the heuristics in heuristics.py when the sidecar is down.
Items are records (id) or corpus chunks ('path#idx'); a chunk takes the factors of a fresh ingest
gist. Sensitive chunks serve their path only.
"""
import hashlib
import math
import re
from dataclasses import dataclass
from datetime import timedelta

import numpy as np

from emily_memory import heuristics, sidecar
from emily_memory.store import days, now, parse_ts, tokens

K_RRF = 60
LEG_K = 40
SEEDS = 10
MAX_RECORDS = 8
FLOOR = 0.15
BUDGET = {"0": 0, "S": 300, "M": 800, "L": 1500}
CHUNK_MATURITY = 0.5
HISTORICAL_GRACE = timedelta(days=1)
UNSCOPED = "unscoped"
TEMPORAL = re.compile(
    r"\b(yesterday|today|tonight|last (week|month|year|time|session)|ago|earlier|previously|used to|"
    r"back then|history|when (did|was)|before|since|(19|20)\d\d|january|february|march|april|may|june|"
    r"july|august|september|october|november|december)\b",
    re.I,
)


@dataclass
class Item:
    key: str
    kind: str
    node: str
    path: str | None
    description: str
    details: str | None
    record: dict | None = None
    labelled: int = 0
    utilized: int = 0
    hybrid: float = 0.0
    score: float | None = None

    @property
    def tokens(self):
        return tokens(self.description, self.details)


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


def counts(item):
    """(injections, utilized); a chunk counts its labelled injections."""
    r = item.record
    return (r["injections"], r["utilized"]) if r else (item.labelled, item.utilized)


def factor(item, now_, value):
    """relevance x maturity factor x injection value; a chunk is a fresh, never-retrieved gist."""
    if item.record:
        r = item.record
        return shape(r, now_) * salience(r, now_) * (0.5 + 0.5 * r["maturity"]) * value
    return 0.5 * (0.5 + 0.5 * CHUNK_MATURITY) * value


def injection_values(store, session, qvec, items):
    cs = [(it.key, *counts(it)) for it in items]
    if store.prof["models_sidecar"]:
        return sidecar.score(store, session, qvec, cs)
    return [heuristics.injection_value(n, u) for _, n, u in cs]


RECORD_COLS = """id, body, lifecycle, resolution, status, maturity, activation_value, activation_at,
    injection_count, injection_utilized, valid_until, body->'provenance'->>'source'"""


def _record_item(row):
    rid, body, lifecycle, resolution, status, maturity, act, act_at, inj, util, valid_until, source = row
    rec = dict(profile=body["relevance_profile"], lifecycle=lifecycle, resolution=resolution, status=status,
               maturity=maturity, activation=act, activation_at=act_at, injections=inj, utilized=util,
               valid_until=valid_until)
    return Item(rid, "record", rid, source, body["description"], body.get("details"), rec)


def _chunk_item(path, idx, path_class, content):
    if path_class == "sensitive":
        return Item(f"{path}#{idx}", "chunk", path, path, path, None)
    first = content.split("\n", 1)[0]
    desc = f"{path} > {first.lstrip('#').strip()}" if first.startswith("#") else path
    return Item(f"{path}#{idx}", "chunk", path, path, desc, content)


def hydrate(store, keys):
    """Items for record ids and 'path#idx' chunk keys, with labelled injection counts for chunks."""
    rids = [k for k in keys if "#" not in k]
    pairs = [k.rsplit("#", 1) for k in keys if "#" in k]
    out = {}
    if rids:
        for row in store.q(f"SELECT {RECORD_COLS} FROM records WHERE id = ANY(%s)", (rids,)):
            out[row[0]] = _record_item(row)
    if pairs:
        rows = store.q(
            """SELECT c.path, c.chunk_idx, c.path_class, c.content FROM chunks c
               JOIN unnest(%s::text[], %s::int[]) AS k(path, idx) ON c.path = k.path AND c.chunk_idx = k.idx""",
            ([p for p, _ in pairs], [int(i) for _, i in pairs]),
        )
        for path, idx, cls, content in rows:
            it = _chunk_item(path, idx, cls, content)
            out[it.key] = it
        ckeys = [k for k in out if "#" in k]
        for key, labelled, utilized in store.q(
            """SELECT record_id, count(*) FILTER (WHERE label IS NOT NULL), count(*) FILTER (WHERE label = 'utilized')
               FROM injections WHERE record_id = ANY(%s) GROUP BY record_id""",
            (ckeys,),
        ):
            out[key].labelled, out[key].utilized = labelled, utilized
    return out


def dense_leg(store, qvec):
    hits = [(f"{p}#{i}", 1.0 - d) for p, i, d in store.q(
        "SELECT path, chunk_idx, embedding <=> %s FROM chunks ORDER BY embedding <=> %s LIMIT %s",
        (qvec, qvec, LEG_K),
    )]
    ids, mat = store.record_matrix()
    if ids:
        sims = mat @ qvec
        hits += [(ids[j], float(sims[j])) for j in np.argsort(-sims)[:LEG_K]]
    return [k for k, _ in sorted(hits, key=lambda h: -h[1])[:LEG_K]]


def lexical_leg(store, cue):
    (lexemes,) = store.q("SELECT tsvector_to_array(to_tsvector('english', %s))", (cue,))[0]
    if not lexemes:
        return []
    tsq = " | ".join("'" + lx.replace("\\", "\\\\").replace("'", "''") + "'" for lx in lexemes)
    rows = store.q(
        """(SELECT path || '#' || chunk_idx, ts_rank_cd(tsv, q, 1) r FROM chunks, to_tsquery('simple', %s) q
            WHERE tsv @@ q ORDER BY r DESC LIMIT %s)
           UNION ALL
           (SELECT id, ts_rank_cd(v, q, 1) r FROM records, to_tsquery('simple', %s) q,
              to_tsvector('english', concat_ws(' ', body->>'description', body->>'summary', body->>'details')) v
            WHERE status <> 'archived' AND v @@ q ORDER BY r DESC LIMIT %s)
           ORDER BY r DESC LIMIT %s""",
        (tsq, LEG_K, tsq, LEG_K, LEG_K),
    )
    return [k for k, _ in rows]


def graph_leg(store, seeds, items, qvec, project):
    """One hop over edges from the seed nodes; a neighbour path resolves to its gist record, else its best chunk."""
    head = []
    if project:
        head = [r for (r,) in store.q("SELECT src FROM edges WHERE kind = 'project' AND dst = %s ORDER BY src", (project,))]
    nodes = [items[k].node for k in seeds if k in items]
    rank = {n: i for i, n in reversed(list(enumerate(nodes)))}
    rows = store.q(
        "SELECT src, dst, kind, weight FROM edges WHERE kind <> 'project' AND (src = ANY(%s) OR dst = ANY(%s))",
        (nodes, nodes),
    )
    hops = {}
    for src, dst, _, w in rows:
        for a, b in ((src, dst), (dst, src)):
            if a in rank and b not in rank:
                hops[b] = min(hops.get(b, (1e9, 0)), (rank[a], -w))
    ordered = [n for n, _ in sorted(hops.items(), key=lambda kv: kv[1])]
    rids = {r for (r,) in store.q("SELECT id FROM records WHERE id = ANY(%s)", (ordered,))}
    paths = [n for n in ordered if n not in rids]
    gist = dict(store.q("SELECT dst, src FROM edges WHERE kind = 'file' AND dst = ANY(%s)", (paths,))) if paths else {}
    rest = [p for p in paths if p not in gist]
    best = {}
    if rest:
        for p, i in store.q(
            """SELECT DISTINCT ON (path) path, chunk_idx FROM chunks WHERE path = ANY(%s)
               ORDER BY path, embedding <=> %s""",
            (rest, qvec),
        ):
            best[p] = f"{p}#{i}"
    seed_keys = set(seeds)
    out = []
    for n in head + ordered:
        key = n if n in rids or n in head else gist.get(n) or best.get(n)
        if key and key not in seed_keys and key not in out:
            out.append(key)
    return out[:LEG_K]


def rrf(legs):
    fused = {}
    for leg in legs:
        for r, k in enumerate(leg, 1):
            fused[k] = fused.get(k, 0.0) + 1.0 / (K_RRF + r)
    return fused


def build_cue(store, cue, session):
    prefix = store.prefixes.get(session)
    extra = (prefix["active_tasks"] + prefix["entities"]) if prefix else []
    return " ".join([cue, *extra])


def excluded(store, session, temporal):
    t = now()
    suppressed = {r for (r,) in store.q("SELECT record_id FROM suppressions WHERE session = %s", (session,))}

    def drop(item):
        if item.key in suppressed:
            return True
        r = item.record
        if not r:
            return False
        if r["status"] == "archived":
            return True
        return (r["status"] == "historical" and not temporal and r["valid_until"] is not None
                and t - r["valid_until"] > HISTORICAL_GRACE)

    return drop


def rank(store, cue, session=None, project=None):
    """(scored candidates best first after exclusion, cue text, cue vector); no floor or budget."""
    text = build_cue(store, cue, session)
    qvec = store.embed_query(text)
    drop = excluded(store, session or UNSCOPED, bool(TEMPORAL.search(cue)))
    dense, lexical = dense_leg(store, qvec), lexical_leg(store, text)
    items = hydrate(store, set(dense) | set(lexical))

    def keep(leg):
        return [k for k in leg if k in items and not drop(items[k])]

    dense, lexical = keep(dense), keep(lexical)
    seeds = sorted(rrf([dense, lexical]).items(), key=lambda kv: -kv[1])[:SEEDS]
    graph = graph_leg(store, [k for k, _ in seeds], items, qvec, project)
    items.update(hydrate(store, [k for k in graph if k not in items]))
    graph = keep(graph)
    fused = rrf([dense, lexical, graph])
    if not fused:
        return [], text, qvec
    top = max(fused.values())
    t = now()
    keys = list(fused)
    values = injection_values(store, session, qvec, [items[k] for k in keys])
    for k, v in zip(keys, values):
        items[k].hybrid = fused[k] / top
        items[k].score = items[k].hybrid * factor(items[k], t, v)
    return sorted((items[k] for k in keys), key=lambda it: -it.score), text, qvec


def activation_set(store, session):
    rows = store.q(
        """SELECT i.record_id FROM injections i
           WHERE i.session = %s AND NOT EXISTS
             (SELECT 1 FROM suppressions s WHERE s.session = i.session AND s.record_id = i.record_id)
           GROUP BY i.record_id ORDER BY min(i.injected_at), i.record_id""",
        (session,),
    )
    keys = [k for (k,) in rows]
    items = hydrate(store, keys)
    return [items[k] for k in keys if k in items and not (items[k].record and items[k].record["status"] == "archived")]


def recall(store, req):
    requested = req["budget_class"]
    session = req.get("session")
    resp = {"schema_version": 1, "budget_class": requested, "token_count": 0, "records": []}
    # -- an explicit '0' from the caller is final; the gate only chooses among the budgets it was offered
    if BUDGET[requested] == 0:
        return resp
    project = req.get("project") or store.projects.get(session)
    carried = activation_set(store, session) if session else []
    ranked, text, qvec = rank(store, req["cue"], session, project)
    budget_class = requested
    if store.prof["models_sidecar"]:
        budget_class = sidecar.gate(store, session, qvec, store.prefix_vec(session), requested)
        resp["budget_class"] = budget_class
    budget = BUDGET[budget_class]
    if budget == 0:
        return resp
    chosen, used = [], 0
    for it, reinjected in [(c, True) for c in carried] + [(r, False) for r in ranked]:
        if len(chosen) == MAX_RECORDS:
            break
        if not reinjected and it.score < FLOOR:
            break
        n = it.tokens
        if any(c.key == it.key for c, _ in chosen) or used + n > budget:
            continue
        chosen.append((it, reinjected))
        used += n
    if not chosen:
        return resp
    cue_hash = hashlib.sha256(text.encode()).hexdigest()[:16]
    ids = dict(store.q(
        """INSERT INTO injections (record_id, session, cue_hash, cue_embedding)
           SELECT unnest(%s::text[]), %s, %s, %s::vector RETURNING record_id, id""",
        ([c.key for c, _ in chosen], session or UNSCOPED, cue_hash, qvec),
    ))
    resp["token_count"] = used
    resp["records"] = [
        {"id": c.key, "injection_id": str(ids[c.key]), "description": c.description, "details": c.details,
         "score": None if re else round(c.score, 4), "reinjected": re}
        for c, re in chosen
    ]
    return resp

