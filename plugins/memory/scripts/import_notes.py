"""Import the typed notes in Claude Code's memory stores once, as records, after the user has read the list.

Used by: hand (main session)
  python3 import_notes.py --list [--stores GLOB ...] [--sensitive NAME ...] [--out FILE]
      one table row per typed note, written to FILE (default: stdout)
  python3 import_notes.py --apply FILE
      one record per row not marked skip, through the short form; a path already imported is skipped
Stores: --stores globs, else the profile's auto_memory_dirs. MEMORY.md and status.md are never notes.
A note's type sets its kind: feedback directive, user fact, project temporal, reference fact.
Scope: the project whose own store (<project>/.claude/memory) holds the note; a note in a shared store is unscoped.
List columns the reader edits:
  asserted_by  assistant as listed; user for a feedback or user note the reader confirms as theirs
  sensitive    yes or blank
  skip         any mark leaves the row out
Each record keeps the note's path as its provenance source, the description as its text, the body as its details.
Ingest skips a path an imported record names, and apply drops the path's chunks.
"""
import argparse
import glob
import hashlib
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN / "scripts"))
sys.path.insert(0, str(PLUGIN))
import emeril_profile as profile  # noqa: E402

METHOD = "import-notes-v1"
KINDS = {"feedback": "directive", "user": "fact", "project": "temporal", "reference": "fact"}
NOT_NOTES = {"MEMORY.md", "status.md"}
COLUMNS = ["path", "type", "name", "description", "kind", "scope", "asserted_by", "sensitive", "skip"]
CELL_SPLIT = re.compile(r"(?<!\\)\|")


def read_note(p):
    """(frontmatter dict, body) of a note file; ({}, text) when it has no frontmatter."""
    text = p.read_text(encoding="utf-8", errors="replace")
    if not text.startswith("---"):
        return {}, text
    _, front, body = text.split("---", 2) if text.count("---") >= 2 else ("", "", text)
    try:
        meta = yaml.safe_load(front) or {}
    except yaml.YAMLError:
        meta = {}
    return (meta if isinstance(meta, dict) else {}), body.strip()


def note_type(meta):
    return (meta.get("metadata") or {}).get("type") or meta.get("type")


def project_of(store_dir):
    # -- <project>/.claude/memory holds one project's notes; any other store is shared
    parent = store_dir.parent
    return parent.parent.name if parent.name == ".claude" else None


def modified(meta, p):
    stamp = (meta.get("metadata") or {}).get("modified")
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return datetime.fromtimestamp(p.stat().st_mtime, timezone.utc)


def typed_notes(patterns):
    seen = set()
    for pattern in patterns:
        for d in sorted(glob.glob(str(Path(pattern).expanduser()))):
            for p in sorted(Path(d).glob("*.md")):
                if p.name in NOT_NOTES or p in seen:
                    continue
                seen.add(p)
                meta, _ = read_note(p)
                if note_type(meta) in KINDS:
                    yield p, meta, project_of(Path(d))


def cell(value):
    return " ".join(str(value or "").split()).replace("|", "\\|")


def render_list(rows):
    out = ["| " + " | ".join(COLUMNS) + " |", "| " + " | ".join("---" for _ in COLUMNS) + " |"]
    out += ["| " + " | ".join(cell(r.get(c)) for c in COLUMNS) + " |" for r in rows]
    return "\n".join(out) + "\n"


def build_rows(patterns, sensitive):
    rows = []
    for p, meta, scope in typed_notes(patterns):
        t = note_type(meta)
        name = str(meta.get("name") or p.stem)
        rows.append({"path": str(p), "type": t, "name": name, "description": meta.get("description") or name,
                     "kind": KINDS[t], "scope": scope, "asserted_by": "assistant",
                     "sensitive": "yes" if name in sensitive else "", "skip": ""})
    return rows


def parse_list(text):
    rows, header = [], None
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip().replace("\\|", "|") for c in CELL_SPLIT.split(line.strip())[1:-1]]
        if header is None:
            header = cells
        elif not set("".join(cells)) <= set("-: "):
            rows.append(dict(zip(header, cells)))
    if header != COLUMNS:
        raise ValueError(f"list header is {header}, not {COLUMNS}")
    return rows


def check_row(row):
    errors = []
    if row["type"] not in KINDS or row["kind"] != KINDS[row["type"]]:
        errors.append(f"kind {row['kind']} does not fit type {row['type']}")
    if row["asserted_by"] not in ("user", "assistant"):
        errors.append(f"asserted_by {row['asserted_by']!r} is neither user nor assistant")
    if row["asserted_by"] == "user" and row["type"] not in ("feedback", "user"):
        errors.append("asserted_by user is for a feedback or user note")
    if not Path(row["path"]).is_file():
        errors.append("no such file")
    return errors


def already(store, path):
    return bool(store.q("SELECT 1 FROM records WHERE body->>'method' = %s AND body->'provenance'->>'source' = %s",
                        (METHOD, path)))


def record_for(row, write, t):
    p = Path(row["path"])
    meta, body = read_note(p)
    note = {"text": row["description"], "kind": row["kind"], "asserted_by": row["asserted_by"]}
    if body:
        note["why"] = body
    if row["scope"]:
        note["scope"] = row["scope"]
    if row["sensitive"].lower() in ("yes", "y", "true"):
        note["sensitive"] = True
    r = write.note_record(note, modified(meta, p))
    r["method"] = METHOD
    r["provenance"].update({"class": "corpus", "source": str(p), "depth": "chunk",
                            "hash": "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest()})
    return r


def apply_list(store, rows):
    from emeril_memory import write
    from emeril_memory.store import now
    stats = {"written": 0, "already": 0, "skipped": 0, "failed": 0}
    for row in rows:
        if row["skip"]:
            stats["skipped"] += 1
            continue
        errors = check_row(row)
        if not errors and already(store, row["path"]):
            stats["already"] += 1
            continue
        if not errors:
            res = write.save(store, record_for(row, write, now()), now(), embed=True)
            errors = res["errors"]
        if errors:
            stats["failed"] += 1
            print(f"{row['path']}: {'; '.join(errors)}")
            continue
        # -- the note is a record now; its ingested chunks and their provenance row go
        with store.lock:
            conn = store.conn()
            with conn.transaction():
                conn.execute("DELETE FROM chunks WHERE path = %s", ("auto_memory:" + row["path"],))
                conn.execute("DELETE FROM provenance WHERE class = 'corpus' AND source = %s",
                             ("auto_memory:" + row["path"],))
        stats["written"] += 1
    return stats


def main():
    ap = argparse.ArgumentParser()
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true")
    mode.add_argument("--apply", metavar="LIST")
    ap.add_argument("--stores", nargs="+")
    ap.add_argument("--sensitive", nargs="+", default=[])
    ap.add_argument("--out")
    a = ap.parse_args()
    if a.list:
        rows = build_rows(a.stores or profile.get("auto_memory_dirs"), set(a.sensitive))
        text = render_list(rows)
        if a.out:
            Path(a.out).parent.mkdir(parents=True, exist_ok=True)
            Path(a.out).write_text(text)
            print(f"{len(rows)} rows to {a.out}")
        else:
            print(text, end="")
        return
    from emeril_memory.store import Store
    stats = apply_list(Store(), parse_list(Path(a.apply).read_text()))
    print("summary " + " ".join(f"{k}={v}" for k, v in stats.items()))
    if stats["failed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
