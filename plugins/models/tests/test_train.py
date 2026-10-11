# Purpose: the three trainers end to end on the synthetic world: refusal below threshold, train, predict, eval, loader, timing.
# Commands: python3 -m pytest -q plugins/models/tests/test_train.py
# Fixture only; the live stores are never read. Run with -s to see the eval verdict lines.
import subprocess
import sys
from pathlib import Path

import pytest
from test_pipeline import exported, gold, labelled_turns, split  # noqa: F401  -- session fixtures

from emily_models import constants as C
from emily_models import harness
from emily_models.io import read_jsonl

TRAIN = Path(__file__).resolve().parents[1] / "train"
sys.path.insert(0, str(TRAIN))
EVAL_KEY = dict(classifier="classifier", gate="gate", predictor="predictor")


def run(script, *args, check=True):
    r = subprocess.run([sys.executable, str(TRAIN / f"{script}.py"), *args], capture_output=True, text=True)
    if check:
        assert r.returncode == 0, r.stderr[-2000:]
    return r


@pytest.mark.parametrize("name", ["classifier", "gate", "predictor"])
def test_refuses_below_threshold(name, exported, tmp_path):  # noqa: F811
    r = run(name, "train", "--features", str(exported[0]), "--out", str(tmp_path / "c.pt"), check=False)
    assert r.returncode != 0 and "threshold NOT MET" in r.stderr and "/" in r.stderr
    assert not (tmp_path / "c.pt").exists()


CASES = [("classifier", []), ("gate", []), ("predictor", []),
         ("classifier", ["--path", "text"]), ("predictor", ["--path", "text"])]


@pytest.mark.parametrize("name,extra", CASES, ids=[f"{n}{'-text' if e else ''}" for n, e in CASES])
def test_train_predict_eval(name, extra, exported, split, tmp_path):  # noqa: F811
    ckpt, pred = tmp_path / "c.pt", tmp_path / "p.jsonl"
    epochs = "1" if extra else "5"
    out = run(name, "train", "--features", str(exported[0]), "--out", str(ckpt), "--force-fixture", "--epochs", epochs, *extra)
    assert "threshold NOT MET, continuing" in out.stdout and ckpt.exists()
    out = run(name, "predict", "--ckpt", str(ckpt), "--split", str(split), "--out", str(pred))
    times = [line for line in out.stdout.splitlines() if line.startswith("cpu inference")]
    print(f"\n{name}{extra}:\n" + "\n".join(times))
    assert len(times) == (1 if extra else 2)
    if not extra:  # -- the text path is reported, not asserted: 12 layers on a shared CPU run over 20 ms
        assert float(times[0].split(": ")[1].split(" ms")[0]) < 20
    lines = harness.report(EVAL_KEY[name], split, pred, None)
    print("\n".join(lines[-2:]))
    assert lines[-1].startswith("verdict: ")


def test_loaders_take_text(exported, tmp_path):  # noqa: F811
    import classifier, gate, predictor
    for mod, call in [(classifier, lambda f: f("a record", "details")),
                      (gate, lambda f: f("a cue", ["a summary"])),
                      (predictor, lambda f: f("a cue", [dict(description="one"), dict(description="two", prior_injections=12, prior_utilized=6)]))]:
        ckpt = tmp_path / f"{mod.__name__}.pt"
        run(mod.__name__, "train", "--features", str(exported[0]), "--out", str(ckpt), "--force-fixture", "--epochs", "2")
        out = call(mod.load(ckpt))
        if mod is classifier:
            assert out["label"] in C.LIFECYCLES and abs(sum(out["probs"].values()) - 1) < 1e-4
        elif mod is gate:
            assert out["budget_class"] in C.CLASSES
        else:
            assert len(out) == 2 and all(0 <= s <= 1 for s in out)


def test_exclude_split_drops_frozen_rows(exported, split):  # noqa: F811
    import trainlib
    frozen = {r["turn_id"] for r in read_jsonl(split / "turns.jsonl")}
    kept = trainlib.load_turn_rows(exported[0], "gate.jsonl", split)
    assert kept and not {r["turn_id"] for r in kept} & frozen
    assert len(trainlib.load_turn_rows(exported[0], "gate.jsonl", None)) > len(kept)
    skip = {r["record_id"] for r in read_jsonl(split / "typing.jsonl")}
    assert not {r["record_id"] for r in trainlib.load_typed_rows(exported[0], split)} & skip
