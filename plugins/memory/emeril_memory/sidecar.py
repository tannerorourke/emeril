"""Client for the models sidecar: budget class and injection values, logged beside the heuristics.

Used by: recall.py when profile key models_sidecar is true
Only a refused connection falls back to the in-process heuristics (the sidecar is optional); any other
failure surfaces. Every call writes one sidecar_log row of derived values: ids, numbers, class letters.
"""
import time

import httpx
from psycopg.types.json import Jsonb

from emeril_memory import heuristics

TIMEOUT = 2.0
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
