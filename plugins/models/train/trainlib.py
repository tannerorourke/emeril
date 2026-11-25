# Purpose: shared pieces of the three trainers: threshold gate, split exclusion, nets, loop, checkpoints, timing, store text lookup.
# Commands: none (imported by classifier.py, gate.py, predictor.py)
import argparse
import random
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F
from torch import nn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from emeril_models import constants as C  # noqa: E402
from emeril_models.io import read_jsonl  # noqa: E402

CPU_LIMIT_MS = 20
DUMMY = " ".join(["word"] * 30)


# -- rows and thresholds
def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def load_turn_rows(features, name, exclude):
    """Gate or predictor rows; with a frozen split, drop its turns, its holdout window, and synthetic rows of its sessions."""
    rows = read_jsonl(Path(features) / name)
    if not exclude:
        return rows
    from emeril_models.export import excluded
    turn_ids, _, start = excluded(exclude)
    sessions = {t.rsplit(":", 1)[0] for t in turn_ids}
    return [r for r in rows if r["turn_id"] not in turn_ids and not (r.get("at") and parse_ts(r["at"]) >= start)
            and not (r.get("synthetic") and r["session"] in sessions)]


def load_typed_rows(features, exclude):
    rows = read_jsonl(Path(features) / "classifier.jsonl")
    if not exclude:
        return rows
    from emeril_models.export import excluded
    skip = excluded(exclude)[1]
    return [r for r in rows if r["record_id"] not in skip]


def require(ok, msg, force):
    if ok:
        print(f"threshold MET: {msg}")
    elif force:
        print(f"threshold NOT MET, continuing under --force-fixture: {msg}")
    else:
        raise SystemExit(f"refusing to train, threshold NOT MET: {msg}")


def require_injections(task, predictor_rows, force):
    real = sum(not r["synthetic"] for r in predictor_rows)
    harmful = sum(r["label"] == "harmful" for r in predictor_rows)
    require(real >= C.MIN_LABELLED and harmful >= C.MIN_HARMFUL,
            f"{task}: {real}/{C.MIN_LABELLED} labelled injections, {harmful}/{C.MIN_HARMFUL} harmful (synthetic included)", force)


def val_mask(groups, seed, frac=0.1):
    """Hold out whole groups (sessions, records) so a group never sits on both sides; none below ten groups."""
    uniq = sorted(set(groups))
    random.Random(seed).shuffle(uniq)
    val = set(uniq[:max(1, int(len(uniq) * frac))]) if len(uniq) >= 10 else set()
    return [g in val for g in groups]


def weights(y, k):
    counts = torch.bincount(y[y >= 0], minlength=k).float()
    return (counts.sum() / (k * counts.clamp(min=1))) ** 0.5


# -- nets: every net returns a dict of logits
def mlp(i, o, hidden=256):
    return nn.Sequential(nn.Linear(i, hidden), nn.GELU(), nn.Dropout(0.1), nn.Linear(hidden, o))


class EmbNet(nn.Module):
    """Shared trunk over frozen embeddings with one linear head per output."""

    def __init__(self, dim, outs, hidden=256):
        super().__init__()
        self.trunk = nn.Sequential(nn.Linear(dim, hidden), nn.GELU(), nn.Dropout(0.1))
        self.heads = nn.ModuleDict({k: nn.Linear(hidden, n) for k, n in outs.items()})

    def forward(self, x):
        h = self.trunk(x)
        return {k: head(h) for k, head in self.heads.items()}


class TextNet(nn.Module):
    """Fine-tuned encoder, CLS pooled, one linear head per output; a text pair makes it a cross-encoder."""

    def __init__(self, model_id, outs, maxlen, pretrained):
        super().__init__()
        from transformers import AutoConfig, AutoModel, AutoTokenizer
        self.enc = AutoModel.from_pretrained(model_id) if pretrained else AutoModel.from_config(AutoConfig.from_pretrained(model_id))
        self.tok = AutoTokenizer.from_pretrained(model_id)
        self.maxlen = maxlen
        self.heads = nn.ModuleDict({k: nn.Linear(self.enc.config.hidden_size, n) for k, n in outs.items()})

    def forward(self, first, second=None):
        dev = next(self.parameters()).device
        enc = self.tok(first, second, truncation=True, max_length=self.maxlen, padding=True, return_tensors="pt").to(dev)
        cls = self.enc(**enc).last_hidden_state[:, 0]
        return {k: head(cls) for k, head in self.heads.items()}


def make_net(cfg, outs, pretrained):
    if cfg["path"] == "emb":
        return EmbNet(cfg["dim"], outs)
    return TextNet(cfg["model_id"], outs, cfg["maxlen"], pretrained)


# -- loop and inference
def take(args, idx, dev):
    return [a[idx].to(dev) if torch.is_tensor(a) else [a[i] for i in idx.tolist()] for a in args]


def ce(logits, y, w=None, ignore_index=-100):
    return F.cross_entropy(logits, y.to(logits.device), weight=None if w is None else w.to(logits.device), ignore_index=ignore_index)


def fit(net, args, loss_of, epochs, lr, bs, seed):
    """loss_of(outputs, idx) -> scalar; args are tensors or lists indexed together."""
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    torch.manual_seed(seed)
    net.to(dev).train()
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=0.01)
    n = len(args[0])
    for ep in range(epochs):
        perm = torch.randperm(n)
        total = 0.0
        for s in range(0, n, bs):
            idx = perm[s:s + bs]
            loss = loss_of(net(*take(args, idx, dev)), idx)
            opt.zero_grad()
            loss.backward()
            opt.step()
            total += loss.item() * len(idx)
        print(f"epoch {ep + 1}/{epochs} loss {total / n:.4f}")
    return net.cpu().eval()


@torch.inference_mode()
def infer(net, args, bs=64):
    n = len(args[0])
    outs = [net(*take(args, torch.arange(s, min(s + bs, n)), "cpu")) for s in range(0, n, bs)]
    return {k: torch.cat([o[k] for o in outs]) for k in outs[0]}


def save(path, cfg, net, **extra):
    torch.save(dict(cfg=cfg, state=net.state_dict(), **extra), path)
    print(f"wrote {path}")


def read(path):
    return torch.load(path, map_location="cpu", weights_only=True)


class Embedder:
    """The embedder the export used: normalised passages, queries with the retrieval instruction."""

    def __init__(self, model_id, prefix):
        from sentence_transformers import SentenceTransformer
        self.model, self.prefix = SentenceTransformer(model_id, device="cpu"), prefix

    def passages(self, texts):
        return torch.from_numpy(self.model.encode(list(texts), normalize_embeddings=True, convert_to_numpy=True)).float()

    def queries(self, texts):
        return self.passages([self.prefix + t for t in texts])


def embedder_meta():
    from emeril_models import memory  # noqa: F401  -- puts the memory plugin on sys.path
    from emeril_memory.store import MODEL_ID, QUERY_PREFIX
    return MODEL_ID, QUERY_PREFIX


def vec(x):
    return torch.as_tensor(x, dtype=torch.float32).reshape(1, -1)


def base_cfg(path, maxlen):
    model_id, prefix = embedder_meta()
    return dict(path=path, model_id=model_id, query_prefix=prefix, maxlen=maxlen)


# -- timing
def time_ms(label, call, per, reps=30, warm=3):
    """Median wall time of call() in milliseconds per candidate, CPU, placeholder strings only."""
    for _ in range(warm):
        call()
    ts = []
    for _ in range(reps):
        t = time.perf_counter()
        call()
        ts.append(time.perf_counter() - t)
    ms = statistics.median(ts) * 1000 / per
    print(f"cpu inference per candidate, {label}: {ms:.2f} ms (limit {CPU_LIMIT_MS} ms), {per} candidate(s) per call, "
          f"{torch.get_num_threads()} threads")
    return ms


# -- text from the live stores, train machine only; never written out
def record_texts(ids):
    from emeril_models import features
    from emeril_models.memory import open_store
    rows = open_store().q(features.CLASSIFIER_SQL, (C.SNOOZE_KEY, list(ids), list(ids)))
    return {r[0]: r[6] for r in rows}


def pair_texts(rows):
    """(cue text, record description) per predictor row, None where the store no longer holds either."""
    from emeril_models import features
    from emeril_models.memory import embed_queries, hydrate, open_store
    store = open_store()
    turns = [t for t in features.load_turns(store) if t["_cue"]]
    cues = {t["turn_id"]: t["_cue"] for t in turns}
    items = hydrate(store, {r["record_id"] for r in rows})
    near = {}
    if any(r["synthetic"] for r in rows):
        embs = embed_queries(store, [t["_cue"] for t in turns]).astype(np.float32)
        for k, t in enumerate(turns):
            near.setdefault(t["session"], []).append(k)
        # -- synthetic rows carry a session and a cue embedding only; take the session's closest cue
        for r in rows:
            if r["synthetic"]:
                ks = near.get(r["session"], [])
                if ks:
                    cues[r["turn_id"]] = turns[ks[int(np.argmax(embs[ks] @ np.asarray(r["cue_embedding"], np.float32)))]]["_cue"]
    return [(cues[r["turn_id"]], items[r["record_id"]].description) if r["turn_id"] in cues and r["record_id"] in items else None
            for r in rows]


# -- command line
def main(description, train_fn, predict_fn, add_train=lambda p: None):
    ap = argparse.ArgumentParser(description=description)
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("train")
    t.add_argument("--features", required=True, help="directory holding gate.jsonl, predictor.jsonl, classifier.jsonl")
    t.add_argument("--out", required=True, help="checkpoint file")
    t.add_argument("--exclude-split", help="frozen split DIR; its turns, records, and holdout window are left out")
    t.add_argument("--force-fixture", action="store_true", help="train below the data threshold; fixtures only")
    t.add_argument("--epochs", type=int)
    t.add_argument("--lr", type=float)
    t.add_argument("--bs", type=int, default=64)
    t.add_argument("--seed", type=int, default=0)
    add_train(t)
    p = sub.add_parser("predict")
    p.add_argument("--ckpt", required=True)
    p.add_argument("--split", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--threads", type=int, default=4, help="torch threads for the timing; the sidecar shares the box")
    a = ap.parse_args()
    if a.cmd == "predict":
        torch.set_num_threads(a.threads)
    (train_fn if a.cmd == "train" else predict_fn)(a)
