# Purpose: write the three derived feature tables and report counts against the data thresholds.
# Commands: none (imported by scripts/export_features.py)
import json
from datetime import datetime
from pathlib import Path

from emeril_models import constants as C
from emeril_models import features, synth
from emeril_models.io import read_jsonl, write_jsonl


def excluded(split_dir):
    """Turn ids, typing record ids, and the holdout start of a frozen split; training must not see them."""
    split = Path(split_dir)
    man = json.loads((split / "manifest.json").read_text())
    start = datetime.fromisoformat(man["holdout_start"].replace("Z", "+00:00"))
    turn_ids = {t["turn_id"] for t in read_jsonl(split / "turns.jsonl")}
    return turn_ids, {r["record_id"] for r in read_jsonl(split / "typing.jsonl")}, start


def export(store, out, synthetic, seed, split=None):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    turns = features.load_turns(store)
    skip_ids, skip_records, start = excluded(split) if split else (set(), set(), None)
    turns = [t for t in turns if t["turn_id"] not in skip_ids and not (start and t["at"] >= start)]
    turns, items, drops = features.usable(store, turns)
    features.embed_turns(store, turns, items)
    gate = [features.gate_row(t) for t in turns]
    real = [r for t in turns for r in features.predictor_rows(t)]
    fake = synth.harm_rows(turns, synth.pool(store), synthetic, seed)
    typed = [r for r in features.classifier_rows(store) if r["record_id"] not in skip_records]
    counts = dict(gate=write_jsonl(out / "gate.jsonl", gate),
                  predictor=write_jsonl(out / "predictor.jsonl", real + fake),
                  classifier=write_jsonl(out / "classifier.jsonl", typed))
    return report(gate, real, fake, typed, drops, counts)


def report(gate, real, fake, typed, drops, counts):
    harmful = sum(r["label"] == "harmful" for r in real)
    syn = {m: sum(r["harm_mode"] == m for r in fake) for m in ("intrusive", "contaminating")}
    per_type = {t: sum(r["lifecycle"] == t for r in typed) for t in C.LIFECYCLES}
    lines = [
        f"gate rows: {counts['gate']} turns",
        f"predictor rows: {len(real)} real, {len(fake)} synthetic ({syn['intrusive']} intrusive, {syn['contaminating']} contaminating)",
        f"classifier rows: {counts['classifier']}, per type {per_type}",
        f"dropped turns: {drops}",
    ]
    ok_inj = len(real) >= C.MIN_LABELLED and harmful + len(fake) >= C.MIN_HARMFUL
    ok_typ = len(typed) >= C.MIN_TYPED and min(per_type.values()) >= C.MIN_PER_TYPE
    inj = f"{len(real)}/{C.MIN_LABELLED} labelled injections, {harmful}+{len(fake)} synthetic/{C.MIN_HARMFUL} harmful"
    lines += [
        f"threshold gate: {'MET' if ok_inj else 'NOT MET'} ({inj})",
        f"threshold predictor: {'MET' if ok_inj else 'NOT MET'} ({inj})",
        f"threshold classifier: {'MET' if ok_typ else 'NOT MET'} "
        f"({len(typed)}/{C.MIN_TYPED} typed records, min per type {min(per_type.values())}/{C.MIN_PER_TYPE})",
    ]
    return lines
