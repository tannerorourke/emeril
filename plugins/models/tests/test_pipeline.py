# Purpose: end to end on the synthetic world: export, splits, eval, and the CLI refusal to overwrite a frozen split.
# Commands: python3 -m pytest -q plugins/models/tests
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from emily_models import constants as C
from emily_models import harness, metrics
from emily_models.export import export
from emily_models.io import read_jsonl, write_jsonl
from emily_models.splits import build

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def labelled_turns(world):
    return [t for t in world["turns"] if all(lab for _, lab in t["ids"])]


@pytest.fixture(scope="session")
def exported(world, tmp_path_factory):
    out = tmp_path_factory.mktemp("export")
    lines = export(world["store"], out, 30, 0)
    return out, lines


@pytest.fixture(scope="session")
def gold(world, tmp_path_factory):
    d = tmp_path_factory.mktemp("gold")
    old = [(i, lab) for t in labelled_turns(world) if t["at"] < world["now"] - timedelta(days=20) for i, lab in t["ids"]]
    flip = {"utilized": "inert", "inert": "utilized"}
    inj = [dict(injection_id=i, label=flip.get(lab, "inert") if n % 4 == 0 else lab) for n, (i, lab) in enumerate(old[:24])]
    typing = [dict(record_id=f"m_fx{i:02d}", label=C.LIFECYCLES[(i + (2 if i < 2 else 0)) % 5]) for i in range(1, 11)]
    write_jsonl(d / "inj.jsonl", inj)
    write_jsonl(d / "typ.jsonl", typing)
    return d / "inj.jsonl", d / "typ.jsonl"


@pytest.fixture(scope="session")
def split(world, gold, tmp_path_factory):
    out = tmp_path_factory.mktemp("split") / "frozen"
    build(world["store"], out, gold[0], gold[1], world["now"])
    return out


def test_constants_match_recall():
    from emily_memory import recall
    assert C.BUDGET == recall.BUDGET and C.MAX_RECORDS == recall.MAX_RECORDS


def test_export_counts_and_threshold(world, exported):
    out, lines = exported
    assert len(read_jsonl(out / "gate.jsonl")) == len(labelled_turns(world))
    real = [r for r in read_jsonl(out / "predictor.jsonl") if not r["synthetic"]]
    assert len(real) == sum(len(t["ids"]) for t in labelled_turns(world))
    assert len(read_jsonl(out / "classifier.jsonl")) == 50
    assert sum("NOT MET" in line for line in lines) == 3


def test_export_is_derived_only(exported):
    out, _ = exported
    for f in out.glob("*.jsonl"):
        text = f.read_text()
        assert "fixture" not in text and "secretword" not in text and "detail" not in text


def test_export_synthetic_flagged(exported):
    rows = read_jsonl(exported[0] / "predictor.jsonl")
    syn = [r for r in rows if r["synthetic"]]
    assert {r["harm_mode"] for r in syn} == {"intrusive", "contaminating"}
    assert all(r["label"] == "harmful" and r["injection_id"].startswith("syn-") for r in syn)
    assert not any(r["synthetic"] for r in rows if isinstance(r["injection_id"], int))


def test_export_priors_are_as_of(exported):
    rows = [r for r in read_jsonl(exported[0] / "predictor.jsonl") if not r["synthetic"]]
    first = {}
    for r in sorted(rows, key=lambda r: (r["at"], r["injection_id"])):
        if r["record_id"] not in first:
            first[r["record_id"]] = r
            assert r["prior_injections"] == 0 and r["prior_utilized"] == 0


def test_export_classifier_sources(exported):
    rows = {r["record_id"]: r for r in read_jsonl(exported[0] / "classifier.jsonl")}
    assert [rows[f"m_fx0{i}"]["label_source"] for i in range(5)] == ["user_retype", "done", "dropped", "snoozed", "consolidation"]
    assert "m_fx50" not in rows


def test_split_contents(world, split):
    man = json.loads((split / "manifest.json").read_text())
    assert man["subsets"]["gold"] > 0 and man["subsets"]["holdout"] == 16
    assert man["gold"]["injections"] == 24 and man["gold"]["typing"] == 10
    assert set(man["files"]) == {"turns.jsonl", "injections.jsonl", "typing.jsonl"}
    inj = read_jsonl(split / "injections.jsonl")
    assert not any(r["synthetic"] for r in inj)
    assert sum(r["hand_label"] is not None for r in inj) == 24
    assert all(r["at"] >= man["holdout_start"] for r in inj if r["subset"] == "holdout")


def test_split_refuses_overwrite(world, split, gold):
    with pytest.raises(SystemExit):
        build(world["store"], split, gold[0], gold[1], world["now"])
    r = subprocess.run([sys.executable, str(SCRIPTS / "splits.py"), "--out", str(split), "--injection-gold", str(gold[0]),
                        "--typing-gold", str(gold[1])], capture_output=True, text=True)
    assert r.returncode != 0 and "refusing to overwrite" in r.stderr


def test_split_rejects_bad_gold(world, gold, tmp_path):
    bad = tmp_path / "bad.jsonl"
    write_jsonl(bad, [dict(injection_id=1, label="great")])
    with pytest.raises(SystemExit):
        build(world["store"], tmp_path / "s", bad, gold[1], world["now"])


def test_export_excludes_split(world, split, tmp_path):
    export(world["store"], tmp_path, 5, 0, split)
    kept = {r["turn_id"] for r in read_jsonl(tmp_path / "gate.jsonl")}
    frozen = {r["turn_id"] for r in read_jsonl(split / "turns.jsonl")}
    assert not kept & frozen
    assert not {r["record_id"] for r in read_jsonl(tmp_path / "classifier.jsonl")} & {r["record_id"] for r in read_jsonl(split / "typing.jsonl")}


def oracle(split, tmp_path):
    turns = read_jsonl(split / "turns.jsonl")
    inj = read_jsonl(split / "injections.jsonl")
    typ = read_jsonl(split / "typing.jsonl")
    p = {}
    p["gate"] = [dict(turn_id=t["turn_id"], budget_class=t["target_class"]) for t in turns]
    p["predictor"] = [dict(injection_id=r["injection_id"], score=C.GAIN[r["label"]]) for r in inj]
    p["classifier"] = [dict(record_id=r["record_id"], label=r["baseline_label"]) for r in typ]
    for name, rows in p.items():
        write_jsonl(tmp_path / f"{name}.jsonl", rows)
    return p


def test_eval_baselines_and_verdicts(split, tmp_path):
    oracle(split, tmp_path)
    spot = tmp_path / "spot.jsonl"
    write_jsonl(spot, [dict(injection_id=i, judge="inert", label="inert" if i % 5 else "utilized") for i in range(10)])
    for model in ("gate", "predictor", "classifier"):
        base = harness.report(model, split, None, None)
        assert base[0] == "judge agreement (spot check): no spot-check file"
        assert base[-1].startswith("verdict: no model")
        assert any("0." in line for line in base)
    gate = harness.report("gate", split, tmp_path / "gate.jsonl", spot)
    assert gate[0] == "judge agreement (spot check): 8/10 = 0.800"
    assert gate[-1] == "verdict: SHIP", "\n".join(gate)
    assert harness.report("predictor", split, tmp_path / "predictor.jsonl", None)[-1] == "verdict: SHIP"
    cls = harness.report("classifier", split, tmp_path / "classifier.jsonl", None)
    assert cls[-1] == "verdict: SHIP"


def test_eval_rejects_bad_models(split, tmp_path):
    turns = read_jsonl(split / "turns.jsonl")
    inj = read_jsonl(split / "injections.jsonl")
    write_jsonl(tmp_path / "g.jsonl", [dict(turn_id=t["turn_id"], budget_class="0") for t in turns])
    write_jsonl(tmp_path / "p.jsonl", [dict(injection_id=r["injection_id"], score=-C.GAIN[r["label"]]) for r in inj])
    write_jsonl(tmp_path / "c.jsonl", [dict(record_id=r["record_id"], label="trigger_event") for r in read_jsonl(split / "typing.jsonl")])
    assert harness.report("gate", split, tmp_path / "g.jsonl", None)[-1] == "verdict: DO NOT SHIP"
    assert harness.report("predictor", split, tmp_path / "p.jsonl", None)[-1] == "verdict: DO NOT SHIP"
    assert harness.report("classifier", split, tmp_path / "c.jsonl", None)[-1] == "verdict: DO NOT SHIP"
    write_jsonl(tmp_path / "short.jsonl", [dict(turn_id=turns[0]["turn_id"], budget_class="M")])
    with pytest.raises(SystemExit):
        harness.report("gate", split, tmp_path / "short.jsonl", None)


def test_eval_detects_tampered_split(split, tmp_path):
    import shutil
    copy = tmp_path / "copy"
    shutil.copytree(split, copy)
    (copy / "typing.jsonl").chmod(0o644)
    (copy / "typing.jsonl").write_text("")
    with pytest.raises(SystemExit):
        harness.report("classifier", copy, None, None)


def test_metrics_hand_values():
    assert metrics.ndcg([2, 1, 0]) == pytest.approx(1.0)
    assert metrics.ndcg([0, 1, 2]) < 1.0
    assert metrics.macro_f1(["durable_fact", "temporal_fact"], ["durable_fact", "durable_fact"]) == pytest.approx(1 / 3)
    items = [dict(tokens=500, label="utilized"), dict(tokens=400, label="inert"), dict(tokens=200, label="utilized")]
    assert metrics.simulate(items, "M") == (700, 700)
    assert metrics.simulate(items, "0") == (0, 0)


def test_eval_cli(split, tmp_path):
    r = subprocess.run([sys.executable, str(SCRIPTS / "eval.py"), "--model", "classifier", "--split", str(split)],
                       capture_output=True, text=True, env=dict(os.environ))
    assert r.returncode == 0 and r.stdout.splitlines()[0].startswith("judge agreement")
