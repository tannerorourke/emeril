"""Shared state for the memory tools: profile, one database connection, the embedder, token counts.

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
sys.path.insert(0, str(PLUGIN.parent / "executor" / "scripts"))
import db  # noqa: E402
import emily_profile as profile  # noqa: E402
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
        self.model = SentenceTransformer(MODEL_ID, device="cpu")
        self.lock = threading.Lock()
        self.prefixes = {}
        self.projects = {}
        self.record_vecs = {}
        self.prefix_vecs = {}
        self._conn = None
        self.embed_query("warm")
        tokens("warm")

    def conn(self):
        # -- reconnect after a database restart; the service outlives the container
        if self._conn is None or self._conn.closed or self._conn.broken:
            self._conn = db.connect()
            self._conn.autocommit = True
            register_vector(self._conn)
        return self._conn

    def q(self, sql, params=()):
        return self.conn().execute(sql, params).fetchall()

    def embed_query(self, text):
        return self.model.encode(QUERY_PREFIX + text, normalize_embeddings=True, convert_to_numpy=True)

    def prefix_vec(self, session):
        """Mean passage embedding of the prefix's recent session summaries (zeros when none), cached per session."""
        if session not in self.prefix_vecs:
            sums = [r["summary"] for r in self.prefixes[session]["recent_sessions"]] if session in self.prefixes else []
            self.prefix_vecs[session] = (self.model.encode(sums, normalize_embeddings=True, convert_to_numpy=True)
                                         .mean(axis=0) if sums else np.zeros(384, dtype=np.float32))
        return self.prefix_vecs[session]

    def record_matrix(self):
        """(ids, matrix) of gist embeddings for non-archived records, re-embedding only changed rows."""
        rows = self.q(
            """SELECT id, updated_at, concat_ws(' ', body->>'description', body->>'summary', body->>'details')
               FROM records WHERE status <> 'archived' ORDER BY id"""
        )
        stale = [(rid, at, text) for rid, at, text in rows if self.record_vecs.get(rid, (None,))[0] != at]
        if stale:
            vecs = self.model.encode([t for _, _, t in stale], normalize_embeddings=True, convert_to_numpy=True)
            for (rid, at, _), v in zip(stale, vecs):
                self.record_vecs[rid] = (at, v)
        live = {rid for rid, _, _ in rows}
        self.record_vecs = {k: v for k, v in self.record_vecs.items() if k in live}
        ids = [rid for rid, _, _ in rows]
        mat = np.stack([self.record_vecs[r][1] for r in ids]) if ids else np.zeros((0, 384), dtype=np.float32)
        return ids, mat
