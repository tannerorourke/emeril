# Purpose: lifecycle classifier, a five-way type head plus a relevance-shape head over a record's description and details.
# Commands: python3 train/classifier.py train --features DIR --out CKPT [--path emb|text] [--exclude-split DIR] [--force-fixture]
#           python3 train/classifier.py predict --ckpt CKPT --split DIR --out FILE
# Library: load(ckpt) -> fn(description, details=None, embedding=None) -> {"label", "probs", "shape"}, CPU.
#          embedding, when given (the record gist embedding), skips the embedder on the emb path.
# Default path emb: MLP over the exported record embedding. Path text: fine-tuned encoder over text read from the live store at train time.
import sys
from pathlib import Path

import torch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trainlib as T  # noqa: E402
from emeril_models import constants as C  # noqa: E402
from emeril_models import metrics  # noqa: E402
from emeril_models.io import read_jsonl, write_jsonl  # noqa: E402

DEFAULTS = dict(emb=dict(epochs=40, lr=1e-3), text=dict(epochs=3, lr=3e-5))
MAXLEN = 192


def outs(shapes):
    return dict(life=len(C.LIFECYCLES), shape=max(1, len(shapes)))


def train(a):
    rows = T.load_typed_rows(a.features, a.exclude_split)
    per = {t: sum(r["lifecycle"] == t for r in rows) for t in C.LIFECYCLES}
    T.require(len(rows) >= C.MIN_TYPED and min(per.values()) >= C.MIN_PER_TYPE,
              f"classifier: {len(rows)}/{C.MIN_TYPED} typed records, per type {per}, need {C.MIN_PER_TYPE} each", a.force_fixture)
    if a.path == "text":
        texts = T.record_texts([r["record_id"] for r in rows])
        print(f"text path: {sum(r['record_id'] not in texts for r in rows)} records without text dropped")
        rows = [r for r in rows if r["record_id"] in texts]
    shapes = sorted({r["shape"] for r in rows if r["shape"]})
    y = torch.tensor([C.LIFECYCLES.index(r["lifecycle"]) for r in rows])
    s = torch.tensor([shapes.index(r["shape"]) if r["shape"] else -1 for r in rows])
    cfg = dict(T.base_cfg(a.path, MAXLEN), dim=len(rows[0]["embedding"]), shapes=shapes)
    args = (torch.tensor([r["embedding"] for r in rows]),) if a.path == "emb" else ([texts[r["record_id"]] for r in rows],)
    is_val = torch.tensor(T.val_mask([r["record_id"] for r in rows], a.seed))
    tr = (~is_val).nonzero().squeeze(1)
    wt, ws = T.weights(y[tr], len(C.LIFECYCLES)), T.weights(s[tr], max(1, len(shapes)))

    def loss_of(out, idx):
        j = tr[idx.cpu()]
        loss = T.ce(out["life"], y[j], wt)
        return loss + 0.5 * T.ce(out["shape"], s[j], ws, -1) if (s[j] >= 0).any() else loss

    net = T.make_net(cfg, outs(shapes), True)
    # -- loss_of indexes into the training subset, so fit sees only that subset
    sub = T.take(args, tr, "cpu")
    net = T.fit(net, sub, loss_of, a.epochs or DEFAULTS[a.path]["epochs"], a.lr or DEFAULTS[a.path]["lr"], a.bs, a.seed)
    if is_val.any():
        va = is_val.nonzero().squeeze(1)
        out = T.infer(net, T.take(args, va, "cpu"))
        pred = [C.LIFECYCLES[i] for i in out["life"].argmax(-1).tolist()]
        truth = [rows[i]["lifecycle"] for i in va.tolist()]
        print(f"val {len(truth)} records: accuracy {sum(p == t for p, t in zip(pred, truth)) / len(truth):.3f}, "
              f"macro-F1 {metrics.macro_f1(truth, pred):.3f}")
    T.save(a.out, cfg, net, trained_on=len(rows))


def load(ckpt):
    blob = T.read(ckpt)
    cfg = blob["cfg"]
    net = T.make_net(cfg, outs(cfg["shapes"]), False)
    net.load_state_dict(blob["state"])
    net.eval()
    emb = T.Embedder(cfg["model_id"], cfg["query_prefix"]) if cfg["path"] == "emb" else None

    @torch.inference_mode()
    def run(description, details=None, embedding=None):
        text = " ".join(t for t in (description, details) if t)
        out = net(T.vec(embedding) if embedding is not None else emb.passages([text])) if emb else net([text])
        p = out["life"].softmax(-1)[0]
        shape = cfg["shapes"][out["shape"][0].argmax().item()] if cfg["shapes"] else None
        return dict(label=C.LIFECYCLES[p.argmax().item()], probs=dict(zip(C.LIFECYCLES, p.tolist())), shape=shape)
    return run


def predict(a):
    blob = T.read(a.ckpt)
    cfg = blob["cfg"]
    net = T.make_net(cfg, outs(cfg["shapes"]), False)
    net.load_state_dict(blob["state"])
    net.eval()
    rows = read_jsonl(Path(a.split) / "typing.jsonl")
    if cfg["path"] == "emb":
        args = (torch.tensor([r["embedding"] for r in rows]),)
    else:
        texts = T.record_texts([r["record_id"] for r in rows])
        args = ([texts[r["record_id"]] for r in rows],)
    pred = T.infer(net, args)["life"].argmax(-1).tolist()
    n = write_jsonl(a.out, [dict(record_id=r["record_id"], label=C.LIFECYCLES[p]) for r, p in zip(rows, pred)])
    print(f"wrote {n} predictions to {a.out}")
    run = load(a.ckpt)
    if cfg["path"] == "emb":
        e = torch.nn.functional.normalize(torch.randn(cfg["dim"]), dim=0)
        T.time_ms("head only, embedding given", lambda: run(T.DUMMY, embedding=e), 1)
    T.time_ms("end to end, text in", lambda: run(T.DUMMY, T.DUMMY), 1)


if __name__ == "__main__":
    T.main("lifecycle classifier", train, predict,
           lambda p: p.add_argument("--path", choices=["emb", "text"], default="emb"))
