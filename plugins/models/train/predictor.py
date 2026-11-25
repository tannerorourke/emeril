# Purpose: injection-value predictor, utilized/inert/harmful over a cue and a record description.
# Commands: python3 train/predictor.py train --features DIR --out CKPT [--path emb|text] [--exclude-split DIR] [--force-fixture]
#           python3 train/predictor.py predict --ckpt CKPT --split DIR --out FILE
# Library: load(ckpt) -> fn(cue, records, cue_embedding=None) -> scores, records = [{"description", "prior_injections",
#          "prior_utilized", "embedding"}], CPU. Embeddings, when given (recall holds both), skip the embedder on the emb path.
# Default path emb: MLP over [cue, record, cue*record, |cue-record|] embeddings. Path text: cross-encoder over the text pair.
# Score is expected gain over the three classes, scaled to 0..1; from ten prior injections it blends with the count baseline.
import sys
from pathlib import Path

import torch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trainlib as T  # noqa: E402
from emeril_models import constants as C  # noqa: E402
from emeril_models import metrics  # noqa: E402
from emeril_models.io import read_jsonl, write_jsonl  # noqa: E402

DEFAULTS = dict(emb=dict(epochs=40, lr=1e-3), text=dict(epochs=3, lr=3e-5))
MAXLEN = 128
CLASSES = list(C.GAIN)
BLEND_AT, BLEND_W = 10, 0.5


def pair(cue, rec):
    return torch.cat([cue, rec, cue * rec, (cue - rec).abs()], dim=-1)


def score(logits, n, u):
    """Expected gain per class, 0..1; with BLEND_AT or more prior injections, mixed with (u+1)/(n+2)."""
    gain = torch.tensor([C.GAIN[k] for k in CLASSES], dtype=torch.float32)
    model = (logits.softmax(-1) * gain).sum(-1) / gain.max()
    n, u = torch.tensor(n, dtype=torch.float32), torch.tensor(u, dtype=torch.float32)
    return torch.where(n >= BLEND_AT, (1 - BLEND_W) * model + BLEND_W * (u + 1) / (n + 2), model)


def inputs(cfg, rows, texts):
    if cfg["path"] == "emb":
        return [pair(torch.tensor([r["cue_embedding"] for r in rows]), torch.tensor([r["record_embedding"] for r in rows]))]
    return [[t[0] for t in texts], [t[1] for t in texts]]


def train(a):
    rows = T.load_turn_rows(a.features, "predictor.jsonl", a.exclude_split)
    T.require_injections("predictor", rows, a.force_fixture)
    texts = None
    if a.path == "text":
        texts = T.pair_texts(rows)
        print(f"text path: {sum(t is None for t in texts)} rows without text dropped")
        rows, texts = [r for r, t in zip(rows, texts) if t], [t for t in texts if t]
    cfg = dict(T.base_cfg(a.path, MAXLEN), dim=4 * len(rows[0]["cue_embedding"]))
    args = inputs(cfg, rows, texts)
    y = torch.tensor([CLASSES.index(r["label"]) for r in rows])
    is_val = torch.tensor(T.val_mask([r["session"] for r in rows], a.seed))
    tr, va = (~is_val).nonzero().squeeze(1), is_val.nonzero().squeeze(1)
    w = T.weights(y[tr], len(CLASSES))
    net = T.make_net(cfg, dict(cls=len(CLASSES)), True)
    net = T.fit(net, T.take(args, tr, "cpu"), lambda out, idx: T.ce(out["cls"], y[tr][idx], w),
                a.epochs or DEFAULTS[a.path]["epochs"], a.lr or DEFAULTS[a.path]["lr"], a.bs, a.seed)
    vi = [i for i in va.tolist() if not rows[i]["synthetic"]]
    if vi:
        vr = [rows[i] for i in vi]
        s = score(T.infer(net, T.take(args, torch.tensor(vi), "cpu"))["cls"], [r["prior_injections"] for r in vr], [r["prior_utilized"] for r in vr])
        base = {r["injection_id"]: (r["prior_utilized"] + 1) / (r["prior_injections"] + 2) for r in vr}
        m, n, _ = metrics.mean_ndcg(vr, dict(zip([r["injection_id"] for r in vr], s.tolist())))
        b, _, _ = metrics.mean_ndcg(vr, base)
        print(f"val {len(vr)} real rows, {n} scored turns: nDCG@{C.NDCG_K} model {m:.3f}, count baseline {b:.3f}")
    T.save(a.out, cfg, net, trained_on=len(rows))


def build(ckpt):
    blob = T.read(ckpt)
    net = T.make_net(blob["cfg"], dict(cls=len(CLASSES)), False)
    net.load_state_dict(blob["state"])
    return blob["cfg"], net.eval()


def predict(a):
    cfg, net = build(a.ckpt)
    rows = read_jsonl(Path(a.split) / "injections.jsonl")
    texts = T.pair_texts(rows) if cfg["path"] == "text" else None
    s = score(T.infer(net, inputs(cfg, rows, texts))["cls"], [r["prior_injections"] for r in rows], [r["prior_utilized"] for r in rows])
    n = write_jsonl(a.out, [dict(injection_id=r["injection_id"], score=v) for r, v in zip(rows, s.tolist())])
    print(f"wrote {n} predictions to {a.out}")
    run = load(a.ckpt)
    k = C.MAX_RECORDS
    if cfg["path"] == "emb":
        e = torch.nn.functional.normalize(torch.randn(cfg["dim"] // 4), dim=0)
        T.time_ms("head only, embeddings given", lambda: run(T.DUMMY, [dict(description=T.DUMMY, embedding=e)] * k, e), k)
    T.time_ms("end to end, text in", lambda: run(T.DUMMY, [dict(description=T.DUMMY)] * k), k)


def load(ckpt):
    cfg, net = build(ckpt)
    emb = T.Embedder(cfg["model_id"], cfg["query_prefix"]) if cfg["path"] == "emb" else None

    @torch.inference_mode()
    def run(cue, records, cue_embedding=None):
        k = len(records)
        descs = [r["description"] for r in records]
        if emb:
            c = T.vec(cue_embedding) if cue_embedding is not None else emb.queries([cue])
            recs = torch.cat([T.vec(r["embedding"]) for r in records]) if "embedding" in records[0] else emb.passages(descs)
            out = net(pair(c.expand(k, -1), recs))
        else:
            out = net([cue] * k, descs)
        return score(out["cls"], [r.get("prior_injections", 0) for r in records], [r.get("prior_utilized", 0) for r in records]).tolist()
    return run


if __name__ == "__main__":
    T.main("injection-value predictor", train, predict,
           lambda p: p.add_argument("--path", choices=["emb", "text"], default="emb"))
