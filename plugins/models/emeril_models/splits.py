# Purpose: build the frozen evaluation split from user gold files and a time-sliced holdout.
# Commands: none (imported by scripts/splits.py)
# Split DIR holds turns.jsonl (gate-shaped rows plus subset), injections.jsonl (predictor-shaped rows plus subset,
# judge_label, hand_label), typing.jsonl (classifier rows plus hand_label, baseline_label) and manifest.json.
# The manifest is written last; its presence is what freezes the directory.
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from emeril_models import constants as C
from emeril_models import features
from emeril_models.io import read_jsonl, sha256, write_jsonl

FILES = ["turns.jsonl", "injections.jsonl", "typing.jsonl"]


def gold(path, key, labels):
    rows = read_jsonl(path)
    ids = [r[key] for r in rows]
    bad = [r for r in rows if set(r) != {key, "label"} or r["label"] not in labels]
    if bad or len(set(ids)) != len(ids):
        raise SystemExit(f"{path}: need unique rows with exactly {key} and label in {labels}; {len(bad)} malformed, "
                         f"{len(ids) - len(set(ids))} duplicate")
    return {r[key]: r["label"] for r in rows}


def build(store, out, injection_gold, typing_gold, cutoff):
    out = Path(out)
    if (out / "manifest.json").exists():
        raise SystemExit(f"refusing to overwrite frozen split {out}")
    hand = gold(injection_gold, "injection_id", C.JUDGE_LABELS)
    typed = gold(typing_gold, "record_id", C.LIFECYCLES)
    cutoff = cutoff if cutoff.tzinfo else cutoff.replace(tzinfo=timezone.utc)
    start = cutoff - timedelta(days=C.HOLDOUT_DAYS)

    turns = features.load_turns(store)
    owner = {i["injection_id"]: t["turn_id"] for t in turns for i in t["injections"]}
    missing = set(hand) - set(owner)
    if missing:
        raise SystemExit(f"{len(missing)} gold injection ids not in the store")
    gold_turns = {owner[i] for i in hand}
    subset = {t["turn_id"]: "gold" for t in turns if t["turn_id"] in gold_turns}
    subset |= {t["turn_id"]: "holdout" for t in turns if start <= t["at"] < cutoff and t["turn_id"] not in gold_turns}
    chosen, items, drops = features.usable(store, [t for t in turns if t["turn_id"] in subset])
    if sum(subset[t["turn_id"]] == "gold" for t in chosen) < len(gold_turns):
        raise SystemExit(f"gold turns not usable (unlabelled, no cue in transcript, or record gone): {drops}")
    features.embed_turns(store, chosen, items)
    for t in chosen:
        for i in t["injections"]:
            i["judge"] = i["label"]
            if i["injection_id"] in hand:
                i["hand"] = i["label"] = hand[i["injection_id"]]
    rows = features.classifier_rows(store, sorted(typed))
    if len(rows) != len(typed):
        raise SystemExit("typing gold record ids not all in the store")
    for r in rows:
        r["hand_label"], r["baseline_label"] = typed[r["record_id"]], r.pop("lifecycle")

    out.mkdir(parents=True, exist_ok=True)
    counts = dict(
        turns=write_jsonl(out / "turns.jsonl", [dict(features.gate_row(t), subset=subset[t["turn_id"]]) for t in chosen]),
        injections=write_jsonl(out / "injections.jsonl", [dict(r, subset=subset[t["turn_id"]])
                                                          for t in chosen for r in features.predictor_rows(t)]),
        typing=write_jsonl(out / "typing.jsonl", rows))
    for f in FILES:
        os.chmod(out / f, 0o444)
    manifest = dict(
        frozen_at=features.iso(datetime.now(timezone.utc)), cutoff=features.iso(cutoff), holdout_start=features.iso(start),
        holdout_days=C.HOLDOUT_DAYS, rows=counts,
        subsets={s: sum(subset[t["turn_id"]] == s for t in chosen) for s in ("gold", "holdout")},
        gold=dict(injections=len(hand), by_label={k: list(hand.values()).count(k) for k in C.JUDGE_LABELS},
                  typing=len(typed), typing_by_label={k: list(typed.values()).count(k) for k in C.LIFECYCLES}),
        dropped_holdout_turns=drops, files={f: sha256(out / f) for f in FILES},
        gold_inputs={"injection_gold": sha256(injection_gold), "typing_gold": sha256(typing_gold)})
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    os.chmod(out / "manifest.json", 0o444)
    return manifest
