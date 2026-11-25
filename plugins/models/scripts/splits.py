# Purpose: freeze the evaluation split from gold files plus a time-sliced holdout; refuses to overwrite.
# Commands: python3 scripts/splits.py --out DIR --injection-gold FILE --typing-gold FILE [--cutoff ISO8601]
# Injection gold, jsonl, one line per hand-relabelled injection: {"injection_id": 123, "label": "utilized"}
#   label is one of utilized, inert, intrusive, contaminating, obstructive
# Typing gold, jsonl, one line per hand-confirmed record: {"record_id": "m_...", "label": "durable_fact"}
#   label is one of durable_fact, temporal_fact, open_intention, bounded_directive, trigger_event
# Holdout: turns whose first injection falls in the 14 days before the cutoff (default now), not in the gold.
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--injection-gold", required=True)
    ap.add_argument("--typing-gold", required=True)
    ap.add_argument("--cutoff", help="ISO 8601, UTC if no offset; default now")
    a = ap.parse_args()
    if (Path(a.out) / "manifest.json").exists():
        sys.exit(f"refusing to overwrite frozen split {a.out}")
    from emeril_models.memory import open_store
    from emeril_models.splits import build
    cutoff = datetime.fromisoformat(a.cutoff.replace("Z", "+00:00")) if a.cutoff else datetime.now(timezone.utc)
    print(json.dumps(build(open_store(), a.out, a.injection_gold, a.typing_gold, cutoff), indent=1))


if __name__ == "__main__":
    main()
