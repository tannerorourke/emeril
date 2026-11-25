# Purpose: score the heuristic baselines and a model's predictions on a frozen split; print the shipping verdict.
# Commands: none (imported by scripts/eval.py)
# Predictions, jsonl and covering every row of the split:
#   gate        {"turn_id": "...", "budget_class": "0|S|M|L"}
#   predictor   {"injection_id": 123, "score": 0.7}
#   classifier  {"record_id": "...", "label": "<lifecycle>"}
# Spot check, jsonl: {"injection_id": 123, "judge": "inert", "label": "utilized"} (judge label, then hand label)
import json
from pathlib import Path

from emeril_models import constants as C
from emeril_models import metrics
from emeril_models.io import read_jsonl, sha256

SUBSETS = ["gold", "holdout"]


def load_split(split):
    split = Path(split)
    man = json.loads((split / "manifest.json").read_text())
    for name, digest in man["files"].items():
        if sha256(split / name) != digest:
            raise SystemExit(f"{name} does not match the manifest; the split has been modified")
    data = {n: read_jsonl(split / f"{n}.jsonl") for n in ("turns", "injections", "typing")}
    assert not any(r.get("synthetic") for r in data["injections"]), "synthetic rows in an evaluation split"
    return man, data


def predictions(path, key, rows, id_key):
    got = {r[id_key]: r[key] for r in read_jsonl(path)}
    missing = [r[id_key] for r in rows if r[id_key] not in got]
    if missing:
        raise SystemExit(f"{path}: {len(missing)} of {len(rows)} {id_key} values have no prediction")
    return got


def agreement(pairs):
    hit = sum(a == b for a, b in pairs)
    return f"{hit}/{len(pairs)} = {hit / len(pairs):.3f}" if pairs else "no rows"


def judge_lines(model, data, spot):
    spot_rows = read_jsonl(spot) if spot else []
    first = agreement([(r["judge"], r["label"]) for r in spot_rows]) if spot_rows else "no spot-check file"
    lines = [f"judge agreement (spot check): {first}"]
    if model != "classifier":
        lines.append("judge agreement (injection gold): " + agreement(
            [(r["judge_label"], r["hand_label"]) for r in data["injections"] if r["hand_label"]]))
    return lines


def ratio_change(base, new):
    return (new / base - 1) if base else (float("inf") if new else 0.0)


def verdict(passes, scored):
    if not scored:
        return "verdict: no model predictions given, nothing to ship"
    return "verdict: SHIP" if passes and all(passes) else "verdict: DO NOT SHIP"


def gate(data, pred_path):
    lines, passes = [], []
    for s in SUBSETS:
        turns = [t for t in data["turns"] if t["subset"] == s]
        if not turns:
            lines.append(f"[{s}] no turns")
            continue
        base = metrics.gate_score(turns, {t["turn_id"]: C.BASELINE_CLASS for t in turns})
        lines.append(f"[{s}] {len(turns)} turns; fixed {C.BASELINE_CLASS}: utilized tokens per injected token "
                     f"{base['ratio']:.3f}, retention {base['retention']:.3f}")
        if s == "gold" and base["ratio"] > C.GATE_SUFFICIENT:
            lines.append(f"[{s}] fixed ratio above {C.GATE_SUFFICIENT}: the fixed budget is already sufficient, a gate model is not worth building")
        choice = {t["turn_id"]: C.BASELINE_CLASS for t in turns}
        if pred_path:
            choice = predictions(pred_path, "budget_class", turns, "turn_id")
            m = metrics.gate_score(turns, choice)
            gain = ratio_change(base["ratio"], m["ratio"])
            ok = gain >= C.GATE_MARGIN and m["retention"] >= C.GATE_RETENTION_FLOOR * base["retention"]
            passes.append(ok)
            lines.append(f"[{s}] model: ratio {m['ratio']:.3f}, retention {m['retention']:.3f}, change {gain:+.1%} "
                         f"(need {C.GATE_MARGIN:+.0%} and retention >= {C.GATE_RETENTION_FLOOR} x baseline) "
                         f"{'pass' if ok else 'fail'}")
        lines.append(f"[{s}] calibration, by chosen class: n, match with target, over, under, ratio")
        lines += [f"    {r['cls']}: {r['n']}, {r['match']:.2f}, {r['over']:.2f}, {r['under']:.2f}, {r['ratio']:.3f}"
                  for r in metrics.calibration(turns, choice)]
    return lines + [verdict(passes, pred_path)]


def predictor(data, pred_path):
    lines, passes = [], []
    for s in SUBSETS:
        rows = [r for r in data["injections"] if r["subset"] == s]
        if not rows:
            lines.append(f"[{s}] no rows")
            continue
        base_score = {r["injection_id"]: (r["prior_utilized"] + 1) / (r["prior_injections"] + 2) for r in rows}
        base, n, skipped = metrics.mean_ndcg(rows, base_score)
        lines.append(f"[{s}] {n} scored turns ({skipped} skipped: fewer than two candidates or equal labels); "
                     f"baseline (utilized+1)/(injections+2) nDCG@{C.NDCG_K} {base:.3f}")
        if pred_path:
            m, _, _ = metrics.mean_ndcg(rows, predictions(pred_path, "score", rows, "injection_id"))
            ok = m - base >= C.PREDICTOR_MARGIN
            passes.append(ok)
            lines.append(f"[{s}] model nDCG@{C.NDCG_K} {m:.3f}, delta {m - base:+.3f} (need {C.PREDICTOR_MARGIN:+.2f}) "
                         f"{'pass' if ok else 'fail'}")
    return lines + [verdict(passes, pred_path)]


def classifier(data, pred_path):
    rows = data["typing"]
    truth = [r["hand_label"] for r in rows]
    base = [r["baseline_label"] for r in rows]
    lines = [f"[gold] {len(rows)} records; consolidation typing: macro-F1 {metrics.macro_f1(truth, base):.3f}, "
             f"agreement with hand {agreement(list(zip(base, truth)))}"]
    passes = []
    if pred_path:
        got = predictions(pred_path, "label", rows, "record_id")
        pred = [got[r["record_id"]] for r in rows]
        agree = sum(p == b for p, b in zip(pred, base)) / len(rows)
        ok = agree > C.CLASSIFIER_AGREEMENT
        passes.append(ok)
        lines.append(f"[gold] model: macro-F1 {metrics.macro_f1(truth, pred):.3f}, agreement with consolidation typing "
                     f"{agree:.3f} (need > {C.CLASSIFIER_AGREEMENT}) {'pass' if ok else 'fail'}")
        lines.append("[gold] the one-tenth cost clause is not measured here")
    return lines + [verdict(passes, pred_path)]


def report(model, split, pred_path, spot):
    man, data = load_split(split)
    head = judge_lines(model, data, spot)
    body = dict(gate=gate, predictor=predictor, classifier=classifier)[model](data, pred_path)
    return head + [f"model: {model}; split: {split}; frozen {man['frozen_at']}; cutoff {man['cutoff']}"] + body
