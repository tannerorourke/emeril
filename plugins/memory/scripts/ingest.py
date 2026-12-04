"""Ingest the profile's inputs into the memory stores, incrementally.

Used by: hand, the memory service, and cron
  python3 ingest.py [--only corpus|traces|ledger|transcripts|auto_memory] [--dry-run]
Inputs come from the profile: corpus_root, traces_dir, thoughts_ledger, transcripts_dir, auto_memory_dirs.

Design
  provenance (class, source, hash, last_seen) decides what is new; a changed source has its rows replaced
  in one transaction, an unchanged one is skipped. Each row also carries asserted_by, whose statement the
  source is, and modified_at, the file's modified time, refreshed on every visit.
  A vanished source: for corpus and auto_memory its chunks and provenance row are deleted and its gist record,
    if any, is set to status archived (counters kept), one transaction per source. For corpus the path's
    outgoing mentions edges are deleted too; the archived gist record's own edges stay, so a revival finds them. Nothing is removed from a
    group that saw 0 sources or would lose more than half of its known sources; that run prints one line
    saying so. traces, ledger, and transcripts only report a vanished source. The summary line's removed=<n>
    counts the sources removed, or under --dry-run the sources a real run would remove.
  Revival: a corpus source applied with no provenance row sets its archived gist record back to active.
  corpus: markdown by heading then ~300-token windows, embedded locally. Chunks of a path matching
    sensitive_paths keep no content and a passage of at most 60 tokens; the embedding still comes from
    the full chunk. Normal paths keep the chunk as content and passage (tsv covers it).
  gist records: MOC files and files with frontmatter description or title become semantic durable_fact
    records (id from the path, activation counters survive re-ingest) with edges: file (record to its
    path), project (record to frontmatter project-tag), mentions (path to path, from wikilinks).
    Sensitive paths get chunks only: no gist record, no mention edges.
  traces: one episodes row per trace json, provenance class trace.
  ledger: open lines become open_intention records, provenance class ledger. Existing records are kept
    (closing them is consolidation's job).
  transcripts: one episodes row per session file directly under a project dir (subagent logs skipped);
    project is the project dir name, trace holds message counts, no summary.
  auto_memory: markdown chunked like the corpus, path prefixed auto_memory: , provenance class corpus.
    A path an imported record (import_notes.py) names as its source is skipped, and never counted as gone.
A run that changed anything ends with a priors refresh, so new chunks and gist records are recallable at once.
"""
import argparse
import glob
import hashlib
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import jsonschema
import torch
import yaml
from pgvector.psycopg import register_vector
from psycopg.types.json import Jsonb
from sentence_transformers import SentenceTransformer
from transformers import AutoTokenizer

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db  # noqa: E402
import emeril_profile as profile  # noqa: E402

MODEL_ID = "BAAI/bge-small-en-v1.5"
TARGET, OVERLAP, PASSAGE = 300, 30, 60
GROUPS = ["corpus", "traces", "ledger", "transcripts", "auto_memory"]
CLASS = {"corpus": "corpus", "auto_memory": "corpus", "traces": "trace", "ledger": "ledger", "transcripts": "episode"}
AUTO = "auto_memory:"
SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "record.schema.json").read_text())
VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)
LEDGER_LINE = re.compile(r"^- \[(.)\] (\S+) \| (.*?) \| (.*?) \| (.*) \^(\w+)$")
WIKILINK = re.compile(r"\[\[([^\]|#^]+)")
HEADING = re.compile(r"^(#{1,6})\s")
FRONT = re.compile(r"\A---\n(.*?)\n---\n?", re.S)

stats = dict(seen=0, changed=0, chunks=0, records=0, edges=0, episodes=0, deleted=0, removed=0)
REMOVING = ("corpus", "auto_memory")
_model = None
_tok = None


def tokenizer():
    global _tok
    if _tok is None:
        _tok = AutoTokenizer.from_pretrained(MODEL_ID)
    return _tok


def model():
    global _model
    if _model is None:
        _model = SentenceTransformer(MODEL_ID, device="cuda" if torch.cuda.is_available() else "cpu")
    return _model


def ntok(texts):
    enc = tokenizer()(texts, add_special_tokens=False, truncation=False)["input_ids"]
    return [len(ids) for ids in enc]


def head_tokens(text, n):
    # -- original text up to the end of token n, so it re-tokenizes to at most n
    enc = tokenizer()(text, add_special_tokens=False, return_offsets_mapping=True, truncation=False)
    offs = enc["offset_mapping"]
    return text if len(offs) <= n else text[: offs[n - 1][1]]


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def file_hash(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return "sha256:" + h.hexdigest()


def now():
    return datetime.now(timezone.utc)


def iso(dt) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


# -- chunking

def split_front(text):
    m = FRONT.match(text)
    if not m:
        return {}, text
    try:
        meta = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return {}, text[m.end():]
    return (meta if isinstance(meta, dict) else {}), text[m.end():]


def sections(body):
    # -- (heading line, text) per heading, ignoring headings inside code fences
    out, head, buf, fence = [], "", [], False
    for line in body.splitlines():
        if line.startswith("```"):
            fence = not fence
        if not fence and HEADING.match(line):
            out.append((head, buf))
            head, buf = line, []
        else:
            buf.append(line)
    out.append((head, buf))
    return out


def windows(lines):
    # -- greedy ~TARGET-token windows over lines (long lines split by words), OVERLAP tokens carried over
    units = []
    lens = dict(zip(lines, ntok(lines))) if lines else {}
    for line in lines:
        if not line.strip():
            units.append(line)
        elif lens[line] > TARGET:
            words = line.split()
            step = max(1, TARGET * 3 // 4)
            units += [" ".join(words[i : i + step]) for i in range(0, len(words), step)]
        else:
            units.append(line)
    counts = ntok(units) if units else []
    out, cur, size = [], [], 0
    for u, c in zip(units, counts):
        if cur and size + c > TARGET:
            out.append("\n".join(x for x, _ in cur))
            keep, k = [], 0
            for prev, pc in reversed(cur):
                if k + pc > OVERLAP:
                    break
                keep.insert(0, (prev, pc))
                k += pc
            cur, size = keep, k
        cur.append((u, c))
        size += c
    out.append("\n".join(x for x, _ in cur))
    return [w.strip() for w in out if w.strip()]


def chunk_text(body):
    chunks = []
    for head, lines in sections(body):
        for w in windows(lines):
            chunks.append(f"{head}\n{w}".strip() if head and not w.startswith(head) else w)
    return chunks


# -- sources

def md_files(root):
    root = Path(root)
    return sorted(p for p in root.rglob("*.md") if not any(part.startswith(".") for part in p.relative_to(root).parts))


def is_sensitive(rel, globs):
    return any(PurePosixPath(rel).full_match(g) for g in globs)


def resolve_link(target, paths, stems):
    t = target.strip()
    t = t[:-3] if t.endswith(".md") else t
    if f"{t}.md" in paths:
        return f"{t}.md"
    hits = stems.get(PurePosixPath(t).name.lower(), [])
    return hits[0] if len(hits) == 1 else None


def gist_id(path):
    return "m_g" + hashlib.sha256(path.encode()).hexdigest()[:24]


def words(text, n=10):
    return " ".join(text.split()[:n])


def asserted_by(cls, source):
    # -- whose statement a source is: the ledger is the user's, auto-memory the assistant's, other corpus files documents
    if cls == "ledger":
        return "user"
    if cls == "corpus":
        return "assistant" if source.startswith(AUTO) else "document"
    return "assistant" if cls == "episode" else "tool"


def mtime_of(p):
    return datetime.fromtimestamp(p.stat().st_mtime, timezone.utc)


def new_body(rid, *, project, lifecycle, resolution, profile_, desc, prov_class, source, hash_, depth, valid_from,
             method, entities, details=None, summary=None):
    at = iso(now())
    body = {
        "id": rid, "schema_version": 1, "store": "semantic", "project": project, "method": method,
        "lifecycle": lifecycle, "relevance_profile": profile_, "valid_from": iso(valid_from), "valid_until": None,
        "status": "active", "maturity": 0.5, "activation": {"value": 0.0, "at": at},
        "access": {"memory": 0, "total": 0, "by_surface": {}, "last": None},
        "injections": {"count": 0, "utilized": 0, "harmful": 0},
        "encoding": {"task": None, "entities": entities, "session": None, "at": iso(valid_from)},
        "provenance": {"class": prov_class, "source": source, "hash": hash_, "asserted_by": asserted_by(prov_class, source),
                       "depth": depth, "perceived_at": at},
        "description": desc,
    }
    if resolution:
        body["resolution"] = resolution
    if details:
        body["details"] = details
    if summary:
        body["summary"] = summary
    VALIDATOR.validate(body)
    return body


KEEP = ("maturity", "activation", "access", "injections")


def put_record(conn, body):
    cols = (
        body["id"], body["schema_version"], body["store"], body["project"], body["lifecycle"], body.get("resolution"),
        body["status"], body["maturity"], body["activation"]["value"], body["activation"]["at"],
        body["valid_from"], Jsonb(body),
    )
    # -- a re-ingest refreshes the content fields and keeps the earned counters
    conn.execute(
        """INSERT INTO records (id, schema_version, store, project, lifecycle, resolution, status, maturity,
             activation_value, activation_at, valid_from, body)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (id) DO UPDATE SET project = excluded.project, valid_from = excluded.valid_from,
             updated_at = now(),
             body = excluded.body || jsonb_build_object('maturity', records.body->'maturity',
               'activation', records.body->'activation', 'access', records.body->'access',
               'injections', records.body->'injections')""",
        cols,
    )
    stats["records"] += 1


def put_edges(conn, edges):
    for src, dst, kind in edges:
        conn.execute("INSERT INTO edges (src, dst, kind) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", (src, dst, kind))
    stats["edges"] += len(edges)


def embed(texts):
    return model().encode(texts, batch_size=64, normalize_embeddings=True, convert_to_numpy=True)


def write_chunks(conn, path, path_class, chunks):
    conn.execute("DELETE FROM chunks WHERE path = %s", (path,))
    if not chunks:
        return
    vecs = embed(chunks)
    for i, (text, vec) in enumerate(zip(chunks, vecs)):
        sensitive = path_class == "sensitive"
        passage = head_tokens(text, PASSAGE) if sensitive else text
        conn.execute(
            """INSERT INTO chunks (path, path_class, chunk_idx, content, passage, embedding, model_id, hash)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (path, path_class, i, None if sensitive else text, passage, vec, MODEL_ID, sha(text.encode())),
        )
    stats["chunks"] += len(chunks)


# -- groups: each yields (class, source, hash, apply) where apply(conn) rewrites the source's rows

def corpus_items(prof):
    root = Path(prof["corpus_root"])
    files = md_files(root)
    rels = [p.relative_to(root).as_posix() for p in files]
    paths = set(rels)
    stems = {}
    for r in rels:
        stems.setdefault(PurePosixPath(r).stem.lower(), []).append(r)
    for p, rel in zip(files, rels):
        yield "corpus", rel, file_hash(p), (lambda conn, p=p, rel=rel: apply_corpus(conn, p, rel, prof, paths, stems)), mtime_of(p)


def apply_corpus(conn, p, rel, prof, paths, stems):
    text = p.read_text(encoding="utf-8", errors="replace")
    meta, body = split_front(text)
    sensitive = is_sensitive(rel, prof["sensitive_paths"])
    write_chunks(conn, rel, "sensitive" if sensitive else "normal", chunk_text(body))
    conn.execute("DELETE FROM edges WHERE src = %s AND kind = 'mentions'", (rel,))
    if sensitive:
        return
    links = {resolve_link(t, paths, stems) for t in WIKILINK.findall(body)} - {None, rel}
    put_edges(conn, [(rel, dst, "mentions") for dst in sorted(links)])
    is_moc = bool(re.match(r"^\d+ .*MOC\.md$", PurePosixPath(rel).name))
    desc = meta.get("description") or meta.get("title")
    if not (is_moc or desc):
        return
    rid = gist_id(rel)
    project = meta.get("project-tag") or meta.get("project")
    stem = PurePosixPath(rel).stem
    mtime = mtime_of(p)
    rec = new_body(
        rid, project=project, lifecycle="durable_fact", resolution=None, profile_={"shape": "constant"},
        desc=words(str(desc or stem)), prov_class="corpus", source=rel, hash_=file_hash(p), depth="gist",
        valid_from=mtime, method="ingest-gist-v1", entities=[stem],
        summary=str(meta["description"]) if meta.get("description") else None,
    )
    conn.execute("DELETE FROM edges WHERE src = %s", (rid,))
    put_record(conn, rec)
    put_edges(conn, [(rid, rel, "file")] + ([(rid, str(project), "project")] if project else []))


def auto_memory_items(prof):
    seen = set()
    for pattern in prof["auto_memory_dirs"]:
        for d in sorted(glob.glob(pattern)):
            for p in sorted(Path(d).glob("*.md")):
                if p not in seen:
                    seen.add(p)
                    src = AUTO + str(p)
                    yield "corpus", src, file_hash(p), (lambda conn, p=p, src=src: apply_auto(conn, p, src)), mtime_of(p)


def apply_auto(conn, p, src):
    _, body = split_front(p.read_text(encoding="utf-8", errors="replace"))
    write_chunks(conn, src, "normal", chunk_text(body))


def traces_items(prof):
    root = Path(prof["traces_dir"])
    for p in sorted(root.rglob("*.json")) if root.is_dir() else []:
        rel = p.relative_to(root).as_posix()
        yield "trace", rel, file_hash(p), (lambda conn, p=p: apply_trace(conn, p)), mtime_of(p)


def apply_trace(conn, p):
    data = json.loads(p.read_text())
    conn.execute(
        """INSERT INTO episodes (session_id, project, started, ended, trace, hash) VALUES (%s,%s,%s,%s,%s,%s)
           ON CONFLICT (session_id) DO UPDATE SET project = excluded.project, started = excluded.started,
             ended = excluded.ended, trace = excluded.trace, hash = excluded.hash""",
        (data["run_id"], data.get("project"), parse_ts(data.get("opened")), parse_ts(data.get("closed")),
         Jsonb(data), file_hash(p)),
    )
    stats["episodes"] += 1


def ledger_items(prof):
    p = Path(prof["thoughts_ledger"])
    if p.is_file():
        yield "ledger", str(p), file_hash(p), (lambda conn: apply_ledger(conn, p)), mtime_of(p)


def apply_ledger(conn, p):
    mtime = datetime.fromtimestamp(p.stat().st_mtime, timezone.utc)
    for line in p.read_text().splitlines():
        m = LEDGER_LINE.match(line)
        if not m or m.group(1) != " ":
            continue
        _, date, cat, cue, text, tid = m.groups()
        rec = new_body(
            "m_l" + hashlib.sha256(f"{p}#{tid}".encode()).hexdigest()[:24], project=None, lifecycle="open_intention",
            resolution="open", profile_={"shape": "until_resolved"}, desc=words(text), prov_class="ledger",
            source=f"{p}#{tid}", hash_=sha(line.encode()), depth="gist", valid_from=parse_ts(date) or mtime,
            method="ingest-ledger-v1", entities=[cat], details=text,
        )
        # -- never overwrite: the record may have earned counters or been closed since
        exists = conn.execute("SELECT 1 FROM records WHERE id = %s", (rec["id"],)).fetchone()
        if not exists:
            put_record(conn, rec)


def transcript_items(prof):
    root = Path(prof["transcripts_dir"])
    for p in sorted(root.glob("*/*.jsonl")):
        yield "episode", str(p.relative_to(root)), file_hash(p), (lambda conn, p=p, root=root: apply_transcript(conn, p, root)), mtime_of(p)


def apply_transcript(conn, p, root):
    counts, first, last, n = {}, None, None, 0
    with open(p, encoding="utf-8") as f:
        for line in f:
            d = json.loads(line)
            n += 1
            if d.get("type") in ("user", "assistant", "system"):
                counts[d["type"]] = counts.get(d["type"], 0) + 1
            ts = d.get("timestamp")
            if ts:
                first, last = min(first or ts, ts), max(last or ts, ts)
    conn.execute(
        """INSERT INTO episodes (session_id, project, started, ended, trace, hash) VALUES (%s,%s,%s,%s,%s,%s)
           ON CONFLICT (session_id) DO UPDATE SET project = excluded.project, started = excluded.started,
             ended = excluded.ended, trace = excluded.trace, hash = excluded.hash""",
        (p.stem, p.parent.name, parse_ts(first), parse_ts(last), Jsonb({"lines": n, "messages": counts}), file_hash(p)),
    )
    stats["episodes"] += 1


ITEMS = {
    "corpus": corpus_items, "traces": traces_items, "ledger": ledger_items,
    "transcripts": transcript_items, "auto_memory": auto_memory_items,
}


def imported_paths(conn):
    # -- a note imported as a record is that record's now; its file is not ingested or counted as gone
    return {s for (s,) in conn.execute(
        "SELECT DISTINCT body->'provenance'->>'source' FROM records WHERE body->>'method' = 'import-notes-v1'")}


def run_group(conn, group, prof, dry):
    cls = CLASS[group]
    known = {s: h for s, h in conn.execute("SELECT source, hash FROM provenance WHERE class = %s", (cls,))}
    imported = imported_paths(conn) if group in ("corpus", "auto_memory") else set()
    seen = set()
    for _, source, hash_, apply, *rest in ITEMS[group](prof):
        if group == "auto_memory" and source[len(AUTO):] in imported:
            continue
        modified = rest[0] if rest else None
        stats["seen"] += 1
        seen.add(source)
        if known.get(source) == hash_:
            conn.execute(
                "UPDATE provenance SET last_seen = now(), modified_at = %s WHERE class = %s AND source = %s",
                (modified, cls, source),
            )
            conn.commit()
            continue
        stats["changed"] += 1
        if dry:
            continue
        with conn.transaction():
            apply(conn)
            if group == "corpus" and source not in known:
                revive(conn, source)
            conn.execute(
                """INSERT INTO provenance (class, source, hash, asserted_by, modified_at) VALUES (%s,%s,%s,%s,%s)
                   ON CONFLICT (class, source) DO UPDATE SET hash = excluded.hash, last_seen = now(),
                     asserted_by = excluded.asserted_by, modified_at = excluded.modified_at""",
                (cls, source, hash_, asserted_by(cls, source), modified),
            )
    in_group = (lambda s: s.startswith(AUTO)) if group == "auto_memory" else (
        (lambda s: not s.startswith(AUTO)) if group == "corpus" else (lambda s: True))
    known_here = [s for s in known if in_group(s) and s not in imported]
    gone = sorted(s for s in known_here if s not in seen)
    stats["deleted"] += len(gone)
    if gone:
        print(f"{group}: {len(gone)} sources gone (first: {gone[0]})")
    if not gone or group not in REMOVING:
        return
    if not seen:
        print(f"{group}: nothing removed, the group saw 0 sources")
        return
    if len(gone) * 2 > len(known_here):
        print(f"{group}: nothing removed, {len(gone)} of {len(known_here)} known sources are gone (more than half)")
        return
    for source in gone:
        if not dry:
            remove_source(conn, group, source)
        stats["removed"] += 1


def revive(conn, source):
    # -- a corpus file back after removal: its archived gist record goes active again, counters untouched
    conn.execute(
        """UPDATE records SET status = 'active', body = jsonb_set(body, '{status}', '"active"'),
             updated_at = now() WHERE id = %s AND status = 'archived'""",
        (gist_id(source),),
    )


def remove_source(conn, group, source):
    # -- one transaction: the source's chunks, its mentions edges and gist record (corpus only), its provenance row
    with conn.transaction():
        conn.execute("DELETE FROM chunks WHERE path = %s", (source,))
        if group == "corpus":
            conn.execute("DELETE FROM edges WHERE src = %s AND kind = 'mentions'", (source,))
            conn.execute(
                """UPDATE records SET status = 'archived', body = jsonb_set(body, '{status}', '"archived"'),
                     updated_at = now() WHERE id = %s AND status <> 'archived'""",
                (gist_id(source),),
            )
        conn.execute("DELETE FROM provenance WHERE class = %s AND source = %s", (CLASS[group], source))
    conn.commit()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=GROUPS)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    t0 = time.time()
    prof = profile.load()
    with db.connect() as conn:
        register_vector(conn)
        for group in [a.only] if a.only else GROUPS:
            run_group(conn, group, prof, a.dry_run)
        if (stats["changed"] or stats["removed"]) and not a.dry_run:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            from emeril_memory import priors
            stats.update({f"priors_{k}": v for k, v in priors.refresh(conn, embed).items()})
    stats["elapsed_s"] = round(time.time() - t0, 1)
    print("summary " + " ".join(f"{k}={v}" for k, v in stats.items()) + (" (dry run)" if a.dry_run else ""))


if __name__ == "__main__":
    main()
