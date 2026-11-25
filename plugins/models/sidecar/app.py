# Purpose: one FastAPI process on 127.0.0.1 serving the gate, injection-value, and typing endpoints.
# Commands: python3 -m sidecar.app            (cwd: plugins/models; port from profile key models_port)
#           python3 scripts/service.py install|start|stop|status
# Every endpoint answers {"heuristic", "model", "served", "flag"}. A model slot is null until a callable is
# registered in MODELS; "served" is the model only when its flag is on and its output is not null.
# Flags: profile key models_flags {gate, score, type}, overridden by env EMERIL_MODELS_FLAG_<ENDPOINT>=1|0.
# Heuristics are emeril_memory.heuristics, the functions recall runs in process.
import os
import sys
from pathlib import Path

PLUGINS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PLUGINS / "memory"))
sys.path.insert(0, str(PLUGINS / "memory" / "scripts"))
import emeril_profile as profile  # noqa: E402
import uvicorn  # noqa: E402
from emeril_memory import heuristics  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from pydantic import BaseModel  # noqa: E402

PROFILE = profile.load()
ENDPOINTS = ("gate", "score", "type")
# -- endpoint name to callable(request) -> output; null until a trained model is loaded
MODELS = dict.fromkeys(ENDPOINTS)
FLAGS = {e: os.environ.get(f"EMERIL_MODELS_FLAG_{e.upper()}", str(PROFILE["models_flags"][e])).lower() in ("1", "true")
         for e in ENDPOINTS}

app = FastAPI(title="emeril-models")


class GateRequest(BaseModel):
    cue_embedding: list[float]
    prefix_embedding: list[float] | None = None
    requested: str = "M"


class Candidate(BaseModel):
    id: str
    injections: int
    utilized: int
    record_embedding: list[float] | None = None


class ScoreRequest(BaseModel):
    cue_embedding: list[float]
    candidates: list[Candidate]


class TypeRequest(BaseModel):
    description: str
    details: str | None = None
    lifecycle: str | None = None
    shape: str | None = None


def respond(name, req, heuristic):
    fn = MODELS[name]
    model = fn(req) if fn else None
    served = "model" if FLAGS[name] and model is not None else "heuristic"
    return {"heuristic": heuristic, "model": model, "served": served, "flag": FLAGS[name]}


@app.get("/health")
def health():
    return {"status": "ok", "models": {e: MODELS[e] is not None for e in ENDPOINTS}, "flags": FLAGS}


@app.post("/gate")
def gate(req: GateRequest):
    return respond("gate", req, heuristics.gate_class(req.requested))


@app.post("/score")
def score(req: ScoreRequest):
    return respond("score", req, [heuristics.injection_value(c.injections, c.utilized) for c in req.candidates])


@app.post("/type")
def type_(req: TypeRequest):
    return respond("type", req, heuristics.type_rule(req.lifecycle, req.shape))


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PROFILE["models_port"], log_level="warning")
