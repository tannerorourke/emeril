# Purpose: export derived feature tables (gate, predictor, classifier) and report data thresholds.
# Commands: python3 scripts/export_features.py --out DIR [--synthetic N] [--seed S] [--exclude-split DIR]
# Writes gate.jsonl, predictor.jsonl, classifier.jsonl under DIR. Embeddings, labels, ids, counts only.
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from emeril_models.export import export  # noqa: E402
from emeril_models.memory import open_store  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--synthetic", type=int, default=200, help="synthetic rows per harm mode")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--exclude-split", help="frozen split DIR; its turns, records, and holdout window are left out")
    a = ap.parse_args()
    print("\n".join(export(open_store(), a.out, a.synthetic, a.seed, a.exclude_split)))


if __name__ == "__main__":
    main()
