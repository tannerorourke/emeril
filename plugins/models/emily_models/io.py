# Purpose: jsonl read and write, content hashing, and embedding rounding.
# Commands: none (imported)
import hashlib
import json
from pathlib import Path


def vec(v):
    return [round(float(x), 5) for x in v]


def write_jsonl(path, rows):
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")
    return len(rows)


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line]


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()
