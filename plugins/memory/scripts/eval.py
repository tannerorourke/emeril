"""Score recall against a cue set: recall@5 and precision@5 over the ranked candidates.

  python3 eval.py CUES.json [--per-cue]
CUES.json: [{"cue": str, "expected": [record id or corpus path, ...], "project": str?}]
Ranks in process with the service's pipeline, before the floor and budget, and writes no injections.
With profile key rerank true the ranking calls the models sidecar, which must be up, and logs one
sidecar_log row per cue.
An item hits an expected entry by its id, or by its corpus path (a chunk's path, a record's source).
  recall@5     share of a cue's expected entries hit in its top 5, averaged over cues
  precision@5  share of the top 5 that hit any expected entry, averaged over cues
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from emeril_memory.recall import rank  # noqa: E402
from emeril_memory.store import Store  # noqa: E402

K = 5


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cues")
    ap.add_argument("--per-cue", action="store_true")
    a = ap.parse_args()
    cues = json.loads(Path(a.cues).read_text())
    store = Store()
    rs, ps = [], []
    for c in cues:
        expected = set(c["expected"])
        top = rank(store, c["cue"], project=c.get("project"))[0][:K]
        hit = [{it.key, it.path} & expected for it in top]
        rs.append(len(set().union(*hit)) / len(expected))
        ps.append(sum(bool(h) for h in hit) / K)
        if a.per_cue:
            print(f"r@5={rs[-1]:.2f} p@5={ps[-1]:.2f}  {c['cue']}")
    print(f"cues={len(cues)} recall@5={sum(rs) / len(rs):.3f} precision@5={sum(ps) / len(ps):.3f}")


if __name__ == "__main__":
    main()
