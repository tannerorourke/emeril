"""memory_peek: the cheapest cached representation of a corpus path at or deeper than the requested depth.

Used by: service.py (memory_peek)
  summary  the file's gist record summary
  gist     the file's gist record description
  chunk    the gist record's details, else the path's stored chunks in order
Depths are tried from the requested one downward (summary, gist, chunk). Absolute paths under
corpus_root are made relative. Sensitive paths store no chunk text, so chunk depth there is not found.
"""
from pathlib import Path

from emeril_memory.store import tokens

DEPTHS = ["summary", "gist", "chunk"]


def corpus_path(store, path):
    root = Path(store.prof["corpus_root"])
    p = Path(path)
    return p.relative_to(root).as_posix() if p.is_absolute() and p.is_relative_to(root) else path


def memory_peek(store, req):
    path = corpus_path(store, req["path"])
    rows = store.q(
        """SELECT r.body->>'summary', r.body->>'description', r.body->>'details' FROM edges e
           JOIN records r ON r.id = e.src WHERE e.kind = 'file' AND e.dst = %s AND r.status <> 'archived'
           ORDER BY r.updated_at DESC LIMIT 1""",
        (path,),
    )
    summary, gist, details = rows[0] if rows else (None, None, None)
    for depth in DEPTHS[DEPTHS.index(req["depth"]):]:
        text = {"summary": summary, "gist": gist, "chunk": details}[depth]
        if depth == "chunk" and not text:
            parts = [c for (c,) in store.q(
                "SELECT content FROM chunks WHERE path = %s AND content IS NOT NULL ORDER BY chunk_idx", (path,)
            )]
            text = "\n\n".join(parts) or None
        if text:
            return {"schema_version": 1, "path": req["path"], "found": True, "depth": depth, "text": text,
                    "token_count": tokens(text)}
    return {"schema_version": 1, "path": req["path"], "found": False, "depth": None, "text": None, "token_count": 0}
