# Purpose: retrieval gate, a budget-class (0, S, M, L) classifier over the cue and the prefix summary.
# Commands: python3 train/gate.py train --features DIR --out CKPT [--exclude-split DIR] [--force-fixture]
#           python3 train/gate.py predict --ckpt CKPT --split DIR --out FILE
# Library: load(ckpt) -> fn(cue, prefix_summaries, cue_embedding=None, prefix_embedding=None) -> {"budget_class", "probs"}, CPU.
#          Embeddings, when given (recall already holds both), skip the embedder.
# Embedding path only: the inputs are two pooled vectors and the label is a four-way budget choice, so a text
# encoder is not tried until this head misses the shipping margin.
import sys
from pathlib import Path

import torch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trainlib as T  # noqa: E402
from emeril_models import constants as C  # noqa: E402
from emeril_models import metrics  # noqa: E402
from emeril_models.io import read_jsonl, write_jsonl  # noqa: E402

EPOCHS, LR = 40, 1e-3
TAUS = [0.4, 0.5, 0.6, 0.7, 0.8, 0.9]


def features(cue, prefix):
    return torch.cat([cue, prefix, cue * prefix], dim=-1)


def choose(probs, tau):
    """Smallest budget class whose cumulative probability of being enough reaches tau."""
    cum = probs.cumsum(-1)
    return [int((c < tau).sum().clamp(max=len(C.CLASSES) - 1)) for c in cum]


def calibrate(rows, probs):
    """Largest utilized-per-injected ratio over tau with retention at or above the floor times the fixed budget's."""
    base = metrics.gate_score(rows, {r["turn_id"]: C.BASELINE_CLASS for r in rows})
    best = (-1.0, TAUS[-1])
    for tau in TAUS:
        m = metrics.gate_score(rows, {r["turn_id"]: C.CLASSES[k] for r, k in zip(rows, choose(probs, tau))})
        if m["retention"] >= C.GATE_RETENTION_FLOOR * base["retention"] and m["ratio"] > best[0]:
            best = (m["ratio"], tau)
    print(f"val {len(rows)} turns: fixed {C.BASELINE_CLASS} ratio {base['ratio']:.3f}, model ratio {best[0]:.3f} at tau {best[1]}")
    return best[1]


def train(a):
    T.require_injections("gate", T.load_turn_rows(a.features, "predictor.jsonl", a.exclude_split), a.force_fixture)
    rows = T.load_turn_rows(a.features, "gate.jsonl", a.exclude_split)
    x = features(torch.tensor([r["cue_embedding"] for r in rows]), torch.tensor([r["prefix_embedding"] for r in rows]))
    y = torch.tensor([C.CLASSES.index(r["target_class"]) for r in rows])
    is_val = torch.tensor(T.val_mask([r["session"] for r in rows], a.seed))
    tr, va = (~is_val).nonzero().squeeze(1), is_val.nonzero().squeeze(1)
    w = T.weights(y[tr], len(C.CLASSES))
    cfg = dict(path="emb", dim=x.shape[1], tau=0.8)
    net = T.EmbNet(cfg["dim"], dict(cls=len(C.CLASSES)))
    net = T.fit(net, [x[tr]], lambda out, idx: T.ce(out["cls"], y[tr][idx], w), a.epochs or EPOCHS, a.lr or LR, a.bs, a.seed)
    if len(va):
        cfg["tau"] = calibrate([rows[i] for i in va.tolist()], T.infer(net, [x[va]])["cls"].softmax(-1))
    cfg.update(T.base_cfg("emb", 0))
    T.save(a.out, cfg, net, trained_on=len(rows))


def build(ckpt):
    blob = T.read(ckpt)
    net = T.EmbNet(blob["cfg"]["dim"], dict(cls=len(C.CLASSES)))
    net.load_state_dict(blob["state"])
    return blob["cfg"], net.eval()


def predict(a):
    cfg, net = build(a.ckpt)
    rows = read_jsonl(Path(a.split) / "turns.jsonl")
    x = features(torch.tensor([r["cue_embedding"] for r in rows]), torch.tensor([r["prefix_embedding"] for r in rows]))
    ks = choose(T.infer(net, [x])["cls"].softmax(-1), cfg["tau"])
    n = write_jsonl(a.out, [dict(turn_id=r["turn_id"], budget_class=C.CLASSES[k]) for r, k in zip(rows, ks)])
    print(f"wrote {n} predictions to {a.out}")
    run = load(a.ckpt)
    e = torch.nn.functional.normalize(torch.randn(cfg["dim"] // 3), dim=0)
    T.time_ms("head only, embeddings given", lambda: run(T.DUMMY, [], e, e), 1)
    T.time_ms("end to end, cue and 3 summaries in", lambda: run(T.DUMMY, [T.DUMMY] * 3), 1)


def load(ckpt):
    cfg, net = build(ckpt)
    emb = T.Embedder(cfg["model_id"], cfg["query_prefix"])

    @torch.inference_mode()
    def run(cue, prefix_summaries, cue_embedding=None, prefix_embedding=None):
        c = T.vec(cue_embedding) if cue_embedding is not None else emb.queries([cue])
        if prefix_embedding is not None:
            p = T.vec(prefix_embedding)
        else:
            p = emb.passages(prefix_summaries).mean(0, keepdim=True) if prefix_summaries else torch.zeros_like(c)
        probs = net(features(c, p))["cls"].softmax(-1)
        return dict(budget_class=C.CLASSES[choose(probs, cfg["tau"])[0]], probs=dict(zip(C.CLASSES, probs[0].tolist())))
    return run


if __name__ == "__main__":
    T.main("retrieval gate", train, predict)
