# Purpose: derive gate, predictor, and classifier rows from the memory stores; embeddings, labels, ids, counts only.
# Commands: none (imported by scripts/export_features.py and scripts/splits.py)
# Record or chunk text is embedded in process and never written. A turn is one recall call, keyed
# (session, cue_hash, injected_at). Its cue is the embedding logged at injection time; older rows without
# one fall back to the session transcript (text read, embedded, dropped). A missing transcript leaves the
# cue unresolved.
import json
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from emeril_models import constants as C
from emeril_models import metrics
from emeril_models.io import vec
from emeril_models.memory import DIM, embed_passages, embed_queries, hydrate

INJECTIONS = """
SELECT i.id, i.record_id, i.session, i.cue_hash, i.label, i.injected_at, i.cue_embedding, s.project, s.transcript_path, s.started,
       count(i.label) OVER w, count(*) FILTER (WHERE i.label = 'utilized') OVER w
FROM injections i LEFT JOIN sessions s ON s.id = i.session
WINDOW w AS (PARTITION BY i.record_id ORDER BY i.injected_at, i.id ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)
ORDER BY i.session, i.injected_at, i.id
"""


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def prompts(path):
    """(timestamp, prompt text) of the user's own prompts in a transcript, oldest first."""
    out = []
    if not Path(path).is_file():
        return out
    for line in open(path):
        d = json.loads(line)
        if d.get("type") == "user" and not d.get("isSidechain") and isinstance(d["message"]["content"], str):
            out.append((datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")), d["message"]["content"]))
    return sorted(out, key=lambda p: p[0])


def cue_for(plist, at):
    window = timedelta(seconds=C.CUE_WINDOW_SECONDS)
    prior = [p for p in plist if at - window <= p[0] <= at]
    return prior[-1][1] if prior else None


def load_turns(store):
    """Raw turns with every injection and as-of prior counts. Keys starting with _ hold text and are never exported."""
    turns, order, cache = {}, {}, {}
    for iid, rid, session, cue_hash, label, at, cue_vec, project, tpath, started, n, u in store.q(INJECTIONS):
        t = turns.setdefault((session, cue_hash, at), dict(
            session=session, project=project, at=at, started=started, _tpath=tpath, _cue_vec=None if cue_vec is None else cue_vec.to_numpy(), injections=[]))
        t["injections"].append(dict(injection_id=iid, record_id=rid, label=label, prior_injections=n, prior_utilized=u))
    out = []
    for (session, _, at), t in turns.items():
        order[session] = order.get(session, 0) + 1
        t["turn"] = order[session]
        t["turn_id"] = f"{session}:{t['turn']}"
        t["_cue"] = None
        if t["_cue_vec"] is None:
            if t["_tpath"] not in cache:
                cache[t["_tpath"]] = prompts(t["_tpath"]) if t["_tpath"] else []
            t["_cue"] = cue_for(cache[t["_tpath"]], at)
        out.append(t)
    return out


def usable(store, turns):
    """Turns that are fully labelled, have a resolved cue, and whose items still exist; plus drop counts."""
    items = hydrate(store, {i["record_id"] for t in turns for i in t["injections"]})
    drops = dict(partially_labelled=0, unresolved_cue=0, missing_item=0)
    keep = []
    for t in turns:
        if any(i["label"] is None for i in t["injections"]):
            drops["partially_labelled"] += 1
        elif t["_cue"] is None and t["_cue_vec"] is None:
            drops["unresolved_cue"] += 1
        elif any(i["record_id"] not in items for i in t["injections"]):
            drops["missing_item"] += 1
        else:
            keep.append(t)
    return keep, items, drops


def prefix_texts(store, t):
    window = timedelta(days=store.prof["summary_window_days"])
    return [s for (s,) in store.q(
        """SELECT summary FROM sessions WHERE closed >= %s AND closed < %s AND summary IS NOT NULL AND id <> %s
           ORDER BY closed DESC""", (t["started"] - window, t["started"], t["session"]))]


def embed_turns(store, turns, items):
    """Attach cue, prefix, and per-injection record embeddings and token counts; pops the cue text."""
    texted = [t for t in turns if t["_cue_vec"] is None]
    embedded = dict(zip(map(id, texted), embed_queries(store, [t["_cue"] for t in texted])))
    cues = [t["_cue_vec"] if t["_cue_vec"] is not None else embedded[id(t)] for t in turns]
    texts = {i["record_id"]: items[i["record_id"]].description for t in turns for i in t["injections"]}
    keys = sorted(texts)
    recs = dict(zip(keys, embed_passages(store, [texts[k] for k in keys])))
    by_session = {}
    for t, cue in zip(turns, cues):
        t["cue"] = cue
        if t["session"] not in by_session:
            sums = prefix_texts(store, t)
            by_session[t["session"]] = embed_passages(store, sums).mean(axis=0) if sums else np.zeros(DIM, np.float32)
        t["prefix"] = by_session[t["session"]]
        t.pop("_cue")
        t.pop("_cue_vec")
        for i in t["injections"]:
            it = items[i["record_id"]]
            i["tokens"] = it.tokens
            i["rec"] = recs[i["record_id"]]
            i["maturity"] = it.record["maturity"] if it.record else None
    return turns


def target_class(items):
    """Smallest budget class whose greedy fill over the logged order still delivers every utilized token."""
    total = sum(i["tokens"] for i in items if i["label"] == "utilized")
    return next((c for c in C.CLASSES if metrics.simulate(items, c)[1] == total), "L")


def gate_row(t):
    util = sum(i["tokens"] for i in t["injections"] if i["label"] == "utilized")
    return dict(
        turn_id=t["turn_id"], session=t["session"], turn=t["turn"], at=iso(t["at"]),
        cue_embedding=vec(t["cue"]), prefix_embedding=vec(t["prefix"]),
        injected_tokens=sum(i["tokens"] for i in t["injections"]), utilized_tokens=util, target_class=target_class(t["injections"]),
        items=[dict(injection_id=i["injection_id"], tokens=i["tokens"], label=i["label"],
                    judge_label=i.get("judge", i["label"])) for i in t["injections"]],
    )


def predictor_rows(t):
    return [dict(
        injection_id=i["injection_id"], turn_id=t["turn_id"], session=t["session"], at=iso(t["at"]),
        record_id=i["record_id"], judge_label=i.get("judge", i["label"]), hand_label=i.get("hand"), cue_embedding=vec(t["cue"]), record_embedding=vec(i["rec"]),
        prior_injections=i["prior_injections"], prior_utilized=i["prior_utilized"], maturity=i["maturity"],
        label="harmful" if i["label"] in C.HARM_MODES else i["label"],
        harm_mode=i["label"] if i["label"] in C.HARM_MODES else None, synthetic=False,
    ) for i in t["injections"]]


CLASSIFIER_SQL = """
SELECT id, lifecycle, resolution, body->>'method', body->'relevance_profile'->>'shape',
       body->'relevance_profile' ? %s, concat_ws(' ', body->>'description', body->>'details')
FROM records WHERE (%s::text[] IS NULL OR id = ANY(%s)) ORDER BY id
"""


def label_source(method, resolution, snoozed):
    if method == C.USER_RETYPE_METHOD:
        return "user_retype"
    if resolution == "done":
        return "done"
    if resolution == "abandoned":
        return "dropped"
    return "snoozed" if snoozed else "consolidation"


def classifier_rows(store, ids=None):
    """Typed records. Default: skip records still carrying the ingest default typing; with ids: those records."""
    rows = store.q(CLASSIFIER_SQL, (C.SNOOZE_KEY, ids, ids))
    if ids is None:
        rows = [r for r in rows if not (r[3] or "").startswith(C.UNTYPED_METHOD_PREFIX)]
    embs = embed_passages(store, [r[6] for r in rows])
    return [dict(record_id=r[0], embedding=vec(e), lifecycle=r[1], shape=r[4],
                 label_source=label_source(r[3], r[2], r[5]), synthetic=False)
            for r, e in zip(rows, embs)]
