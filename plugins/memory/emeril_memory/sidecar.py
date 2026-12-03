"""Client for the models sidecar: budget class and injection values beside the heuristics, and rerank scores.

Used by: recall.py, gate and score when profile key models_sidecar is true, rerank when profile key rerank is true;
hooks.py, reranker_ready when profile key rerank is true
For gate and score only a refused connection falls back to the in-process heuristics (the sidecar is optional);
any other failure surfaces. A rerank call that fails in any way or passes RERANK_TIMEOUT returns None.
Every call writes one sidecar_log row of derived values: ids, numbers, class letters.
"""
import time

import httpx
from psycopg.types.json import Jsonb

from emeril_memory import heuristics

TIMEOUT = 2.0
# -- an idle GPU clocks down and takes 300 to 500 ms for a call it does in 100 warm; the prompt hook
#    allows recall 1.5 s in all
RERANK_TIMEOUT = 0.8
# -- session start asks once before printing the prefix, so the wait stays under the hook's patience
HEALTH_TIMEOUT = 0.3
# -- one pooled client: a fresh httpx client per call builds an ssl context, ~15 ms
CLIENT = httpx.Client(timeout=TIMEOUT)


def post(store, endpoint, payload):
    try:
        r = CLIENT.post(f"http://127.0.0.1:{store.prof['models_port']}/{endpoint}", json=payload, timeout=TIMEOUT)
    except httpx.ConnectError:
        return None
    r.raise_for_status()
    return r.json()


def log(store, endpoint, session, heuristic, resp, ms, model=None):
    served = "fallback" if resp is None else resp["served"]
    flag = False if resp is None else resp["flag"]
    store.conn().execute(
        "INSERT INTO sidecar_log (endpoint, session, heuristic, model, served, flag, ms) VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (endpoint, session, Jsonb(heuristic), None if model is None else Jsonb(model), served, flag, ms),
    )


def served(resp, heuristic):
    return heuristic if resp is None or resp["served"] == "heuristic" else resp["model"]


def gate(store, session, qvec, prefix_vec, requested):
    t0 = time.perf_counter()
    resp = post(store, "gate", {"cue_embedding": qvec.tolist(), "prefix_embedding": prefix_vec.tolist(),
                                "requested": requested})
    heuristic = heuristics.gate_class(requested)
    log(store, "gate", session, heuristic, resp, (time.perf_counter() - t0) * 1000, resp and resp["model"])
    return served(resp, heuristic)


def score(store, session, qvec, counts):
    """Injection values for [(key, injections, utilized)], in order."""
    t0 = time.perf_counter()
    resp = post(store, "score", {"cue_embedding": qvec.tolist(),
                                 "candidates": [{"id": k, "injections": n, "utilized": u} for k, n, u in counts]})
    heuristic = [heuristics.injection_value(n, u) for _, n, u in counts]
    ids = [k for k, _, _ in counts]
    model = resp and resp["model"] and dict(zip(ids, resp["model"]))
    log(store, "score", session, dict(zip(ids, heuristic)), resp, (time.perf_counter() - t0) * 1000, model)
    return served(resp, heuristic)


def reranker_ready(store):
    """True when the sidecar's /health reports the cross-encoder loaded within HEALTH_TIMEOUT."""
    try:
        r = CLIENT.get(f"http://127.0.0.1:{store.prof['models_port']}/health", timeout=HEALTH_TIMEOUT)
        r.raise_for_status()
        return r.json().get("rerank") is not None
    except httpx.HTTPError:
        return False


def rerank(store, session, query, candidates):
    """Cross-encoder scores for [(key, passage, fused score x prior)] in order, or None to fall back.

    The log row holds the fused score x prior by key as its heuristic and every returned score by key,
    a late answer's included, so the floor can be calibrated on what was withheld.
    """
    t0 = time.perf_counter()
    try:
        r = CLIENT.post(f"http://127.0.0.1:{store.prof['models_port']}/rerank",
                        json={"query": query, "passages": [p for _, p, _ in candidates]}, timeout=RERANK_TIMEOUT)
        r.raise_for_status()
        scores = r.json()["scores"]
    except httpx.HTTPError:
        scores = None
    ms = (time.perf_counter() - t0) * 1000
    keys = [k for k, _, _ in candidates]
    model = None if scores is None else dict(zip(keys, scores))
    if ms > RERANK_TIMEOUT * 1000:
        scores = None
    log(store, "rerank", session, {k: f for k, _, f in candidates},
        {"served": "fallback" if scores is None else "model", "flag": True}, ms, model)
    return scores
