"""Public code data for draft distillation: stream a Hugging Face dataset, tokenize with the target's tokenizer,
pack into fixed-length rows; plus the on-disk shard format for precomputed teacher top-k logits.

Used by: distill.py (training, validation, precompute)
  python data.py --tokenizer Qwen/Qwen2.5-Coder-1.5B --dataset codeparrot/codeparrot-clean   print a few packed rows

Split is by content hash, so train and validation never share a document under any shuffle.
"""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import torch
from datasets import load_dataset


def is_val(text, val_permille):
    return int(hashlib.md5(text.encode()).hexdigest()[:8], 16) % 1000 < val_permille


class PackedStream:
    """Rows of seq_len + 1 tokens, documents joined by EOS; resumable through state_dict."""

    def __init__(self, tokenizer, dataset, text_field, seq_len, split, val_permille, shuffle_buffer, seed):
        ds = load_dataset(dataset, split="train", streaming=True)
        want_val = split == "val"
        ds = ds.filter(lambda r: is_val(r[text_field], val_permille) == want_val)
        if not want_val:
            ds = ds.shuffle(seed=seed, buffer_size=shuffle_buffer)
        self.ds, self.tok, self.field, self.row = ds, tokenizer, text_field, seq_len + 1
        self.eos = tokenizer.eos_token_id
        self.buf = []

    def rows(self):
        it = iter(self.ds)
        while True:
            while len(self.buf) < self.row:
                self.buf += self.tok(next(it)[self.field])["input_ids"] + [self.eos]
            row, self.buf = self.buf[:self.row], self.buf[self.row:]
            yield row

    def batches(self, micro_batch):
        rows = self.rows()
        while True:
            yield torch.tensor([next(rows) for _ in range(micro_batch)], dtype=torch.long)

    def state_dict(self):
        return {"ds": self.ds.state_dict(), "buf": self.buf}

    def load_state_dict(self, state):
        self.ds.load_state_dict(state["ds"])
        self.buf = state["buf"]


class TopKWriter:
    """Shards of (ids int32 [N, L+1], idx int32 [N, L, k], logits float16 [N, L, k]) plus meta.json."""

    def __init__(self, out_dir, seq_len, k, rows_per_shard, meta):
        self.dir = Path(out_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.L, self.k, self.n = seq_len, k, rows_per_shard
        self.meta = dict(meta, seq_len=seq_len, k=k, rows_per_shard=rows_per_shard, shards=0, rows=0)
        self.pending = []

    def add(self, ids, idx, logits):
        self.pending += list(zip(ids.cpu().numpy().astype(np.int32), idx.cpu().numpy().astype(np.int32),
                                 logits.float().cpu().numpy().astype(np.float16)))
        while len(self.pending) >= self.n:
            self._flush(self.pending[:self.n])
            self.pending = self.pending[self.n:]

    def _flush(self, rows):
        s = self.dir / f"shard_{self.meta['shards']:05d}"
        for name, j in (("ids", 0), ("idx", 1), ("logits", 2)):
            np.save(f"{s}.{name}.npy", np.stack([r[j] for r in rows]))
        self.meta["shards"] += 1
        self.meta["rows"] += len(rows)
        (self.dir / "meta.json").write_text(json.dumps(self.meta, indent=2))

    def close(self):
        if self.pending:
            self._flush(self.pending)
            self.pending = []


class TopKShards:
    """Sequential reader over TopKWriter output; state is the row cursor."""

    def __init__(self, cache_dir):
        self.dir = Path(cache_dir)
        self.meta = json.loads((self.dir / "meta.json").read_text())
        self.cursor = 0
        self.open = {}

    def batches(self, micro_batch):
        n = self.meta["rows_per_shard"]
        while self.cursor + micro_batch <= self.meta["rows"]:
            rows = [self._row(self.cursor + i, n) for i in range(micro_batch)]
            self.cursor += micro_batch
            yield tuple(torch.from_numpy(np.stack(c)) for c in zip(*rows))

    def _row(self, i, n):
        if i // n not in self.open:
            s = self.dir / f"shard_{i // n:05d}"
            self.open = {i // n: [np.load(f"{s}.{name}.npy", mmap_mode="r") for name in ("ids", "idx", "logits")]}
        return tuple(a[i % n].astype(dt) for a, dt in zip(self.open[i // n], (np.int64, np.int64, np.float32)))

    def state_dict(self):
        return {"cursor": self.cursor}

    def load_state_dict(self, state):
        self.cursor = state["cursor"]


if __name__ == "__main__":
    from transformers import AutoTokenizer
    ap = argparse.ArgumentParser()
    ap.add_argument("--tokenizer", required=True)
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--text-field", default="content")
    ap.add_argument("--seq-len", type=int, default=256)
    args = ap.parse_args()
    tok = AutoTokenizer.from_pretrained(args.tokenizer)
    stream = PackedStream(tok, args.dataset, args.text_field, args.seq_len, "train", 5, 100, 0)
    for i, b in zip(range(2), stream.batches(2)):
        print(b.shape, repr(tok.decode(b[0, :64])))
