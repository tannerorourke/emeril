"""Shared state for the memory tools: profile, a database connection per thread, the embedder, token counts.

Used by: recall.py, prefix.py, peek.py, service.py, scripts/eval.py
Embedder and tokenizer are the ones ingest wrote the chunks with; queries carry the model's
retrieval instruction, passages do not.
"""
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from pgvector.psycopg import register_vector
from sentence_transformers import SentenceTransformer

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN / "scripts"))
import db  # noqa: E402
import emeril_profile as profile  # noqa: E402
from emeril_memory import stamp  # noqa: E402
from ingest import MODEL_ID, ntok  # noqa: E402

QUERY_PREFIX = "Represent this sentence for searching relevant passages: "


def now():
    return datetime.now(timezone.utc)


def iso(dt) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def days(delta) -> float:
    return delta.total_seconds() / 86400


def tokens(*texts) -> int:
    texts = [t for t in texts if t]
    return sum(ntok(texts)) if texts else 0


class Store:
    def __init__(self):
        self.prof = profile.load()
        self.config, self.config_body = stamp.compute(self.prof)
        self.model = SentenceTransformer(MODEL_ID, device="cpu")
        self.lock = threading.Lock()
        self.prefixes = {}
        self.projects = {}
        self.replies = {}
        self.prefix_vecs = {}
        self._local = threading.local()
        self.embed_query("warm")
        tokens("warm")

    def conn(self):
        # -- per thread, so unlocked reads run concurrently; reconnect after a database restart
        c = getattr(self._local, "conn", None)
        if c is None or c.closed or c.broken:
            c = self._local.conn = db.connect()
            c.autocommit = True
            register_vector(c)
        return c

    def q(self, sql, params=()):
        return self.conn().execute(sql, params).fetchall()

    def embed_query(self, text):
        return self.model.encode(QUERY_PREFIX + text, normalize_embeddings=True, convert_to_numpy=True)

    def embed_passages(self, texts):
        return self.model.encode(texts, normalize_embeddings=True, convert_to_numpy=True)

    def prefix_vec(self, session):
        """Mean passage embedding of the prefix's recent session summaries (zeros when none), cached per session."""
        if session not in self.prefix_vecs:
            sums = [r["summary"] for r in self.prefixes[session]["recent_sessions"]] if session in self.prefixes else []
            self.prefix_vecs[session] = (self.model.encode(sums, normalize_embeddings=True, convert_to_numpy=True)
                                         .mean(axis=0) if sums else np.zeros(384, dtype=np.float32))
        return self.prefix_vecs[session]
