# Purpose: sidecar endpoint shapes and flags, the memory-side client with its fallback and log, and the export's cue sources.
# Commands: python3 -m pytest -q plugins/models/tests/test_sidecar.py
import socket
import threading
import time

import numpy as np
import pytest
import uvicorn
from fastapi.testclient import TestClient

from emily_models import features
from emily_memory import heuristics, sidecar  # noqa: I001 (emily_models puts the memory plugin on the path)
from sidecar import app as app_mod

SHAPE = {"heuristic", "model", "served", "flag"}
CUE = [0.1] * 384
CANDS = [dict(id="a", injections=0, utilized=0), dict(id="b", injections=8, utilized=6)]


@pytest.fixture
def client():
    return TestClient(app_mod.app)


def test_health(client):
    body = client.get("/health").json()
    assert body["status"] == "ok" and set(body["flags"]) == {"gate", "score", "type"}


def test_endpoints_serve_heuristic_with_null_model(client):
    out = [client.post("/gate", json=dict(cue_embedding=CUE, requested="S")).json(),
           client.post("/score", json=dict(cue_embedding=CUE, candidates=CANDS)).json(),
           client.post("/type", json=dict(description="x", lifecycle="open_intention")).json()]
    assert all(set(o) == SHAPE and o["model"] is None and o["served"] == "heuristic" for o in out)
    assert out[0]["heuristic"] == "S"
    assert out[1]["heuristic"] == [heuristics.injection_value(0, 0), heuristics.injection_value(8, 6)]
    assert out[2]["heuristic"] == {"lifecycle": "open_intention", "shape": "until_resolved"}


def test_type_rule_fallback(client):
    assert client.post("/type", json=dict(description="x")).json()["heuristic"] == {"lifecycle": "durable_fact", "shape": "constant"}


def test_flag_selects_served(client, monkeypatch):
    monkeypatch.setitem(app_mod.MODELS, "gate", lambda req: "L")
    assert client.post("/gate", json=dict(cue_embedding=CUE)).json() | {} == dict(heuristic="M", model="L", served="heuristic", flag=False)
    monkeypatch.setitem(app_mod.FLAGS, "gate", True)
    assert client.post("/gate", json=dict(cue_embedding=CUE)).json()["served"] == "model"
    monkeypatch.setitem(app_mod.MODELS, "gate", lambda req: None)
    assert client.post("/gate", json=dict(cue_embedding=CUE)).json()["served"] == "heuristic"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live():
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app_mod.app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    yield port
    server.should_exit = True
    thread.join()


def log_rows(store, endpoint):
    return store.q("SELECT served, flag, model IS NULL FROM sidecar_log WHERE endpoint = %s ORDER BY id", (endpoint,))


def test_client_logs_side_by_side(world, live, monkeypatch):
    store = world["store"]
    monkeypatch.setitem(store.prof, "models_port", live)
    q, counts = np.ones(384, np.float32), [("a", 0, 0), ("b", 8, 6)]
    assert sidecar.gate(store, "s", q, np.zeros(384, np.float32), "S") == "S"
    assert sidecar.score(store, "s", q, counts) == [heuristics.injection_value(0, 0), heuristics.injection_value(8, 6)]
    assert log_rows(store, "gate")[-1] == ("heuristic", False, True)
    assert log_rows(store, "score")[-1] == ("heuristic", False, True)


def test_client_falls_back_when_down(world, monkeypatch):
    store = world["store"]
    monkeypatch.setitem(store.prof, "models_port", free_port())
    assert sidecar.gate(store, "s", np.ones(384, np.float32), np.zeros(384, np.float32), "L") == "L"
    assert sidecar.score(store, "s", np.ones(384, np.float32), [("a", 1, 1)]) == [heuristics.injection_value(1, 1)]
    assert log_rows(store, "gate")[-1][0] == "fallback" and log_rows(store, "score")[-1][0] == "fallback"


def with_session_state(store, session, path, cue):
    """Point a session's transcript at path and set its injections' cue embedding; returns an undo callable."""
    old = store.q("SELECT transcript_path FROM sessions WHERE id = %s", (session,))[0][0]
    store.conn().execute("UPDATE sessions SET transcript_path = %s WHERE id = %s", (path, session))
    store.conn().execute("UPDATE injections SET cue_embedding = %s::vector WHERE session = %s", (cue, session))

    def undo():
        store.conn().execute("UPDATE sessions SET transcript_path = %s WHERE id = %s", (old, session))
        store.conn().execute("UPDATE injections SET cue_embedding = NULL WHERE session = %s", (session,))
    return undo


def test_missing_transcript_is_unresolved_cue(world):
    store = world["store"]
    base = features.usable(store, features.load_turns(store))[2]["unresolved_cue"]
    undo = with_session_state(store, "fx-s02", "/nonexistent/transcript.jsonl", None)
    try:
        _, _, drops = features.usable(store, features.load_turns(store))
    finally:
        undo()
    assert drops["unresolved_cue"] == base + 4


def test_stored_cue_embedding_needs_no_transcript(world):
    store = world["store"]
    cue = np.eye(384, dtype=np.float32)[7]
    undo = with_session_state(store, "fx-s02", "/nonexistent/transcript.jsonl", cue)
    try:
        turns, items, drops = features.usable(store, [t for t in features.load_turns(store) if t["session"] == "fx-s02"])
        features.embed_turns(store, turns, items)
    finally:
        undo()
    assert len(turns) == 4 and drops["unresolved_cue"] == 0
    assert all(np.allclose(t["cue"], cue) for t in turns)
