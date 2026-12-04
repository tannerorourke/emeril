"""The configuration stamp: a hash of what decides which records recall serves.

Used by: store.py (computed once at service start), recall.py (written on every injection row)
The hash covers the profile's scoring keys, the reranker's name (none when rerank is off), and a digest of
this package's source files. Path keys and other profile keys are left out, so moving a directory does not
change it; a one-byte change to any source file does.
"""
import hashlib
import json
from pathlib import Path

SCORING_KEYS = ("rerank", "rerank_floor", "models_sidecar", "models_flags", "eviction_turns",
                "contract_version", "render_body", "recall_exclude")
PACKAGE = Path(__file__).resolve().parent


def source_digest(package=PACKAGE) -> str:
    h = hashlib.sha256()
    for p in sorted(package.glob("*.py")):
        h.update(p.name.encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def compute(prof, package=PACKAGE):
    """(hash, body) for a loaded profile."""
    body = {"scoring": {k: prof.get(k) for k in SCORING_KEYS},
            "reranker": prof.get("rerank_model") if prof.get("rerank") else None,
            "source": source_digest(package)}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16], body
