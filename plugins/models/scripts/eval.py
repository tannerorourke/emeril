# Purpose: score a heuristic baseline and optionally a model on a frozen split; print metrics and the shipping verdict.
# Commands: python3 scripts/eval.py --model gate|predictor|classifier --split DIR [--predictions FILE] [--spot-check FILE]
# The first line of the report is the judge agreement rate from the spot-check file. Formats: see emeril_models/harness.py.
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from emeril_models.harness import report  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True, choices=["gate", "predictor", "classifier"])
    ap.add_argument("--split", required=True)
    ap.add_argument("--predictions")
    ap.add_argument("--spot-check")
    a = ap.parse_args()
    print("\n".join(report(a.model, a.split, a.predictions, a.spot_check)))


if __name__ == "__main__":
    main()
