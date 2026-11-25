# Purpose: the one place the models package reaches into the memory plugin: store, hydrate, embedding calls.
# Commands: none (imported)
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "memory"))
from emeril_memory.recall import hydrate  # noqa: E402
from emeril_memory.store import QUERY_PREFIX, Store  # noqa: E402

DIM = 384


def open_store():
    return Store()


def embed_passages(store, texts):
    # -- same model and normalisation the store ingests chunks and record gists with
    if not texts:
        return np.zeros((0, DIM), dtype=np.float32)
    return store.model.encode(list(texts), normalize_embeddings=True, convert_to_numpy=True)


def embed_queries(store, texts):
    return embed_passages(store, [QUERY_PREFIX + t for t in texts])
