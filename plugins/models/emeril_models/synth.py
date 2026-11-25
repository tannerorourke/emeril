# Purpose: synthetic harm negatives for the predictor, built from the store's own sessions and version chains.
# Commands: none (imported by scripts/export_features.py)
# intrusive      a record paired with the cue of a session in another project that never saw it
# contaminating  a superseded record's predecessor served against a cue its successor answered (utilized)
# obstructive is not synthesized. Rows carry synthetic true and are for training only.
import random

from emeril_models.io import vec
from emeril_models.memory import embed_passages

POOL = """SELECT id, project, body->>'description', injection_count, injection_utilized, maturity,
                 body->'version'->>'predecessor'
          FROM records WHERE status <> 'archived' ORDER BY id"""


def pool(store):
    rows = store.q(POOL)
    embs = embed_passages(store, [r[2] for r in rows])
    return {r[0]: dict(project=r[1], injections=r[3], utilized=r[4], maturity=r[5], predecessor=r[6], emb=e)
            for r, e in zip(rows, embs)}


def row(n, mode, turn, rid, rec):
    return dict(
        injection_id=f"syn-{mode}-{n}", turn_id=f"syn-{mode}-{n}", session=turn["session"], at=None, record_id=rid,
        cue_embedding=vec(turn["cue"]), record_embedding=vec(rec["emb"]), prior_injections=rec["injections"],
        prior_utilized=rec["utilized"], maturity=rec["maturity"], label="harmful", harm_mode=mode, synthetic=True)


def intrusive(turns, records, n, rng):
    seen = {(t["session"], i["record_id"]) for t in turns for i in t["injections"]}
    cands = [(t, rid) for t in turns if t["project"] for rid, r in records.items()
             if r["project"] and r["project"] != t["project"] and (t["session"], rid) not in seen]
    return [row(k, "intrusive", t, rid, records[rid]) for k, (t, rid) in enumerate(rng.sample(cands, min(n, len(cands))))]


def contaminating(turns, records, n, rng):
    cands = [(t, records[records[i["record_id"]]["predecessor"]], records[i["record_id"]]["predecessor"])
             for t in turns for i in t["injections"] if i["label"] == "utilized" and i["record_id"] in records
             and records[i["record_id"]]["predecessor"] in records]
    return [row(k, "contaminating", t, rid, rec) for k, (t, rec, rid) in enumerate(rng.sample(cands, min(n, len(cands))))]


def harm_rows(turns, records, n, seed):
    rng = random.Random(seed)
    return intrusive(turns, records, n, rng) + contaminating(turns, records, n, rng)
