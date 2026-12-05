"""memory_recall: cue to a budgeted block of at most 8 records, each logged as an injection.

Used by: service.py (memory_recall), scripts/eval.py (rank only, no writes)
Every step is an index lookup or works on the candidates it returns; nothing scales with prompt length
or store size.
Pipeline
  cue      request cue plus the session prefix's active tasks and entities, cut to its first and last
           CUE_EDGE characters; a request cue of at most SHORT_CUE characters is led by the last
           REPLY_TAIL characters of the session's previous reply, which it often answers. Embedded once
  legs     dense top 40 (hnsw over chunks and records), lexical top 40 (stored tsvectors, OR of the cue's
           rarest lexemes by lexicon document frequency while their summed frequency stays within POSTINGS),
           graph: one hop over edges from the top 10 seeds, capped at 40; a project argument puts that
           project's records at the head of the graph leg
  exclude  items without a prior (written since the last refresh), suppression set, archived records,
           historical records closed over a day ago or suppressed as outdated, unless the cue is temporal,
           chunks and file gist records whose path matches a glob of profile key recall_exclude (ingest
           keeps them, so memory_peek still serves them)
  fuse     reciprocal rank fusion (k 60) divided by the best fused score
  score    hybrid x stored prior (priors.py)
  rerank   with profile key rerank true: the top RERANK_K by score go to the sidecar's cross-encoder as
           (cue text, description and details) pairs; score becomes rerank x prior. A call that fails or
           passes 800 ms leaves no new candidate
  select   activation set first, unscored, except members evicted after profile key eviction_turns
           rows with no new score or candidate mark; then greedy by score to the budget class, at most 8, passing
           rerank >= profile key rerank_floor with rerank on, else score >= 0.15
With profile key models_sidecar true the budget class comes from the sidecar /gate, falling back to the
caller's class when the sidecar is down. Items are records (id) or corpus chunks ('path#idx').
Sensitive chunks serve their path only, and their rerank passage is that path.
Each injection row stores the hybrid and rerank scores it was selected on (a carried row stores neither),
and the contract version and body form (profile keys contract_version, render_body) it was served under,
and the configuration stamp (stamp.py) of the running service, whose body is kept once in configs.
Each returned record carries its labels (labels.py). Under render_body gist, details is the first 200
characters cut at a word; under chunk it is whole.
"""
import hashlib
import re
from dataclasses import dataclass
from datetime import timedelta
from pathlib import PurePosixPath

from psycopg.types.json import Jsonb

from emeril_memory import labels, sidecar
from emeril_memory.store import now, tokens

K_RRF = 60
LEG_K = 40
SEEDS = 10
MAX_RECORDS = 8
FLOOR = 0.15
RERANK_K = 40
BUDGET = {"0": 0, "S": 300, "M": 800, "L": 1500}
CUE_EDGE = 512
REPLY_TAIL = 400
SHORT_CUE = 100
POSTINGS = 200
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
    prior: float = 0.0
    record: dict | None = None
    hybrid: float = 0.0
    score: float | None = None
    rerank: float | None = None
    labels: dict | None = None

    @property
    def tokens(self):
        return tokens(self.description, self.details)

    @property
    def passage(self):
        return f"{self.description}\n{self.details}" if self.details else self.description


RECORD_COLS = """id, body, lifecycle, resolution, status, maturity, activation_value, activation_at,
    injection_count, injection_utilized, valid_until, body->'provenance'->>'source', prior, valid_from"""


def _record_item(row):
    rid, body, lifecycle, resolution, status, maturity, act, act_at, inj, util, valid_until, source, prior, valid_from = row
    rec = dict(profile=body["relevance_profile"], lifecycle=lifecycle, resolution=resolution, status=status,
               maturity=maturity, activation=act, activation_at=act_at, injections=inj, utilized=util,
               valid_until=valid_until, body=body, valid_from=valid_from)
    return Item(rid, "record", rid, source, body["description"], body.get("details"), prior, rec)


def _chunk_item(path, idx, path_class, content, prior, asserted_by, modified_at):
    lab = labels.chunk_labels(asserted_by, modified_at, path_class, now())
    if path_class == "sensitive":
        return Item(f"{path}#{idx}", "chunk", path, path, path, None, prior, labels=lab)
    first = content.split("\n", 1)[0]
    desc = f"{path} > {first.lstrip('#').strip()}" if first.startswith("#") else path
    return Item(f"{path}#{idx}", "chunk", path, path, desc, content, prior, labels=lab)


def hydrate(store, keys):
    """Items for record ids and 'path#idx' chunk keys."""
    rids = [k for k in keys if "#" not in k]
    pairs = [k.rsplit("#", 1) for k in keys if "#" in k]
    out = {}
    if rids:
        for row in store.q(f"SELECT {RECORD_COLS} FROM records WHERE id = ANY(%s)", (rids,)):
            out[row[0]] = _record_item(row)
    if pairs:
        rows = store.q(
            """SELECT c.path, c.chunk_idx, c.path_class, c.content, c.prior, p.asserted_by, p.modified_at FROM chunks c
               JOIN unnest(%s::text[], %s::int[]) AS k(path, idx) ON c.path = k.path AND c.chunk_idx = k.idx
               LEFT JOIN provenance p ON p.class = 'corpus' AND p.source = c.path""",
            ([p for p, _ in pairs], [int(i) for _, i in pairs]),
        )
        for row in rows:
            it = _chunk_item(*row)
            out[it.key] = it
    return out


def dense_leg(store, qvec):
    return [k for k, _ in store.q(
        """(SELECT path || '#' || chunk_idx k, embedding <=> %(q)s d FROM chunks WHERE prior IS NOT NULL
            ORDER BY embedding <=> %(q)s LIMIT %(k)s)
           UNION ALL
           (SELECT id, embedding <=> %(q)s FROM records WHERE prior IS NOT NULL AND status <> 'archived'
            ORDER BY embedding <=> %(q)s LIMIT %(k)s)
           ORDER BY d LIMIT %(k)s""",
        {"q": qvec, "k": LEG_K},
    )]


def lexical_leg(store, cue):
    lexemes = [lx for (lx,) in store.q(
        """SELECT lexeme FROM (SELECT l.lexeme, sum(l.ndoc) OVER (ORDER BY l.ndoc, l.lexeme) AS cum
             FROM unnest(tsvector_to_array(to_tsvector('english', %s))) AS c(lexeme)
             JOIN lexicon l ON l.lexeme = c.lexeme) s WHERE cum <= %s""",
        (cue, POSTINGS),
    )]
    if not lexemes:
        return []
    # -- cast, not to_tsquery: the parser would split a hyphenated lexeme into a phrase
    tsq = " | ".join("'" + lx.replace("\\", "\\\\").replace("'", "''") + "'" for lx in lexemes)
    return [k for k, _ in store.q(
        """(SELECT path || '#' || chunk_idx k, ts_rank_cd(tsv, q, 1) r FROM chunks, (SELECT %(q)s::tsquery q) t
            WHERE tsv @@ q AND prior IS NOT NULL ORDER BY r DESC LIMIT %(k)s)
           UNION ALL
           (SELECT id, ts_rank_cd(tsv, q, 1) r FROM records, (SELECT %(q)s::tsquery q) t
            WHERE tsv @@ q AND prior IS NOT NULL AND status <> 'archived' ORDER BY r DESC LIMIT %(k)s)
           ORDER BY r DESC LIMIT %(k)s""",
        {"q": tsq, "k": LEG_K},
    )]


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
    text = " ".join([cue, *extra])
    if len(text) > 2 * CUE_EDGE:
        return text[:CUE_EDGE] + "\n" + text[-CUE_EDGE:]
    # -- 'yes, both' names no subject; the reply it answers does. A longer prompt carries its own,
    #    and a reply in front of it pulls recall toward the previous topic
    reply = store.replies.get(session, "") if len(cue) <= SHORT_CUE else ""
    return f"{reply}\n{text}" if reply else text


def excluded(store, session, temporal):
    t = now()
    rows = store.q("SELECT record_id, session = %s, mode FROM suppressions WHERE session = %s OR mode = 'outdated'",
                   (session, session))
    suppressed = {r for r, mine, _ in rows if mine}
    # -- a record someone called outdated skips the grace a quiet close gets, in every session
    closed = {r for r, _, mode in rows if mode == "outdated"}

    globs = store.prof["recall_exclude"]

    def drop(item):
        if item.key in suppressed:
            return True
        r = item.record
        # -- a file's gist record carries the file's path as its source
        if (not r or r["body"]["provenance"]["class"] == "corpus") and item.path \
                and any(PurePosixPath(item.path).full_match(g) for g in globs):
            return True
        if not r:
            return False
        if r["status"] == "archived":
            return True
        if r["status"] != "historical" or temporal:
            return False
        return item.key in closed or (r["valid_until"] is not None and t - r["valid_until"] > HISTORICAL_GRACE)

    return drop


def rescore(store, session, text, items):
    scores = sidecar.rerank(store, session, text, [(it.key, it.passage, it.score) for it in items])
    # -- unvetted candidates are noise more often than signal, so a fallback adds none
    if scores is None:
        return []
    for it, s in zip(items, scores):
        it.rerank = s
        it.score = s * it.prior
    return sorted(items, key=lambda it: -it.score)


def rank(store, cue, session=None, project=None):
    """(scored candidates best first after exclusion, cue text, cue vector); no floor or budget."""
    text = build_cue(store, cue, session)
    qvec = store.embed_query(text)
    drop = excluded(store, session or UNSCOPED, bool(TEMPORAL.search(text)))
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
    for k in fused:
        items[k].hybrid = fused[k] / top
        items[k].score = items[k].hybrid * items[k].prior
    ranked = sorted((items[k] for k in fused), key=lambda it: -it.score)
    if store.prof["rerank"]:
        ranked = rescore(store, session, text, ranked[:RERANK_K])
    return ranked, text, qvec


def activation_set(store, session):
    """Items carried from earlier turns; one whose run of rows reaches profile key eviction_turns is skipped."""
    # -- a run counts a member's rows from its latest scored row, past its latest candidate mark; both
    #    reset it, and a skipped member writes no row, so the run is derived from the rows and not held
    rows = store.q(
        """WITH m AS (
             SELECT record_id, coalesce(max(id) FILTER (WHERE hybrid_score IS NOT NULL), 0) scored,
                    coalesce(max(id) FILTER (WHERE candidate), 0) marked, min(injected_at) first
             FROM injections WHERE session = %(s)s GROUP BY record_id)
           SELECT m.record_id FROM m
           WHERE NOT EXISTS (SELECT 1 FROM suppressions s WHERE s.session = %(s)s AND s.record_id = m.record_id)
             AND (SELECT count(*) FROM injections i WHERE i.session = %(s)s AND i.record_id = m.record_id
                  AND i.id >= m.scored AND i.id > m.marked) < %(n)s
           ORDER BY m.first, m.record_id""",
        {"s": session, "n": store.prof["eviction_turns"]},
    )
    keys = [k for (k,) in rows]
    items = hydrate(store, keys)
    return [items[k] for k in keys if k in items and not (items[k].record and items[k].record["status"] == "archived")]


def label_items(store, items):
    """Labels for each chosen item: a chunk's were set at hydration; a record's are read from its body now."""
    t = now()
    preds = [it.record["body"]["version"]["predecessor"] for it in items
             if it.record and (it.record["body"].get("version") or {}).get("predecessor")]
    desc = dict(store.q("SELECT id, body->>'description' FROM records WHERE id = ANY(%s)", (preds,))) if preds else {}
    for it in items:
        if it.record:
            r = it.record
            it.labels = labels.record_labels(r["body"], r["lifecycle"], r["status"], r["valid_from"], t,
                                             desc.get((r["body"].get("version") or {}).get("predecessor")))
            it.labels["pointer"] = it.path if r["body"]["provenance"]["class"] == "corpus" else None
        else:
            it.labels["pointer"] = it.path


def recall(store, req):
    requested = req["budget_class"]
    session = req.get("session")
    version, body_form = store.prof["contract_version"], store.prof["render_body"]
    resp = {"schema_version": 1, "contract_version": version, "budget_class": requested, "token_count": 0,
            "records": []}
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
    reranked, floor = store.prof["rerank"], store.prof["rerank_floor"]
    chosen, used = [], 0
    for it, reinjected in [(c, True) for c in carried] + [(r, False) for r in ranked]:
        if len(chosen) == MAX_RECORDS:
            break
        # -- the rerank gate reads the pair alone: the prior knows nothing about the cue
        if not reinjected and not (it.rerank >= floor if reranked else it.score >= FLOOR):
            continue
        n = it.tokens
        if any(c.key == it.key for c, _ in chosen) or used + n > budget:
            continue
        chosen.append((it, reinjected))
        used += n
    if not chosen:
        return resp
    cue_hash = hashlib.sha256(text.encode()).hexdigest()[:16]
    store.conn().execute("INSERT INTO configs (hash, body) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                         (store.config, Jsonb(store.config_body)))
    ids = dict(store.q(
        """INSERT INTO injections (record_id, session, cue_hash, cue_embedding, hybrid_score, rerank_score,
             contract_version, render_body, config)
           SELECT k, %s, %s, %s::vector, h, r, %s, %s, %s FROM unnest(%s::text[], %s::float8[], %s::float8[]) AS u(k, h, r)
           RETURNING record_id, id""",
        (session or UNSCOPED, cue_hash, qvec, version, body_form, store.config, [c.key for c, _ in chosen],
         [None if re else c.hybrid for c, re in chosen], [None if re else c.rerank for c, re in chosen]),
    ))
    resp["token_count"] = used
    label_items(store, [c for c, _ in chosen])
    resp["records"] = [
        {"id": c.key, "injection_id": str(ids[c.key]), "description": c.description,
         "details": labels.gist(c.details) if body_form == "gist" else c.details,
         "score": None if re else round(c.score, 4), "reinjected": re, **c.labels}
        for c, re in chosen
    ]
    return resp

