"""Distill the draft from the target: KL on temperature-softened logits (full vocab or teacher top-k) plus CE on the
next token, bf16 autocast, gradient checkpointing, micro-batches with accumulation, resumable checkpoints.

  python distill.py configs/smoke.json --out RUN                   train online against the teacher on the GPU
  python distill.py configs/smoke.json --out RUN --resume          continue from RUN/state.pt
  python distill.py configs/smoke.json --out RUN --stop-at 30      stop and checkpoint early, schedule unchanged
  python distill.py configs/full.json --out RUN --precompute ROWS --teacher-cache DIR   write teacher top-k shards
  python distill.py configs/full.json --out RUN --teacher-cache DIR                    train from shards, no teacher

RUN gets config.json, metrics.jsonl, state.pt (optimizer, data cursor, RNG) and ckpt/ (save_pretrained, for evaluate.py).
"""
import argparse
import json
import math
import os
import time
from pathlib import Path

# -- fewer fragmented reserved blocks; the full config fits 8 GB with about 0.6 GB spare only with this
os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

import bitsandbytes as bnb
import torch
import torch.nn.functional as F
from torch.utils.checkpoint import checkpoint
from transformers import AutoModelForCausalLM, AutoTokenizer

from data import PackedStream, TopKShards, TopKWriter
from model import build, count


def kd_terms(s, y, temp, teacher_logits=None, top_idx=None, top_val=None):
    # -- summed KD and CE over one chunk; teacher given as full logits or as top-k (idx, logits)
    s = s.float()
    ce = F.cross_entropy(s, y, reduction="sum")
    log_q = F.log_softmax(s / temp, dim=-1)
    if teacher_logits is not None:
        log_p = F.log_softmax(teacher_logits.float() / temp, dim=-1)
        kd = F.kl_div(log_q, log_p, log_target=True, reduction="sum")
    else:
        log_p = F.log_softmax(top_val.float() / temp, dim=-1)
        kd = (log_p.exp() * (log_p - log_q.gather(-1, top_idx))).sum()
    return kd * temp ** 2, ce


def distill_loss(student_head, h, y, cfg, teacher_head=None, ht=None, top_idx=None, top_val=None):
    """Mean (loss, kd, ce) over all positions, computed in chunks so no full (tokens, vocab) tensor is kept."""
    h, y = h.flatten(0, 1), y.flatten()
    k, temp, n = cfg["top_k"], cfg["temperature"], y.numel()
    if ht is not None:
        ht = ht.flatten(0, 1)
    if top_idx is not None:
        top_idx, top_val = top_idx.flatten(0, 1)[:, :k], top_val.flatten(0, 1)[:, :k]
    kd_sum = ce_sum = 0.0
    for a in range(0, n, cfg["loss_chunk"]):
        b = a + cfg["loss_chunk"]
        if ht is not None and k == 0:
            # -- full-vocab teacher logits recomputed in backward rather than stored
            fn = lambda hc, htc, yc: kd_terms(student_head(hc), yc, temp, teacher_logits=teacher_head(htc))
            kd, ce = checkpoint(fn, h[a:b], ht[a:b], y[a:b], use_reentrant=False)
        else:
            if ht is not None:
                with torch.no_grad():
                    tv, ti = teacher_head(ht[a:b]).topk(k, dim=-1)
            else:
                ti, tv = top_idx[a:b], top_val[a:b]
            fn = lambda hc, yc, ti, tv: kd_terms(student_head(hc), yc, temp, top_idx=ti, top_val=tv)
            kd, ce = checkpoint(fn, h[a:b], y[a:b], ti, tv, use_reentrant=False)
        kd_sum, ce_sum = kd_sum + kd, ce_sum + ce
    kd, ce = kd_sum / n, ce_sum / n
    return cfg["alpha"] * kd + (1 - cfg["alpha"]) * ce, kd, ce


def lr_at(step, cfg, total):
    if step < cfg["warmup"]:
        return cfg["lr"] * (step + 1) / cfg["warmup"]
    t = (step - cfg["warmup"]) / max(1, total - cfg["warmup"])
    lo = cfg["lr"] * cfg["min_lr_ratio"]
    return lo + 0.5 * (cfg["lr"] - lo) * (1 + math.cos(math.pi * t))


def make_optimizer(model, cfg):
    decay = [p for p in model.parameters() if p.dim() >= 2]
    rest = [p for p in model.parameters() if p.dim() < 2]
    groups = [{"params": decay, "weight_decay": cfg["weight_decay"]}, {"params": rest, "weight_decay": 0.0}]
    if cfg["optimizer"] == "adamw8bit":
        return bnb.optim.AdamW8bit(groups, lr=cfg["lr"], betas=(0.9, 0.95))
    return torch.optim.AdamW(groups, lr=cfg["lr"], betas=(0.9, 0.95), fused=True)


def load_teacher(name):
    t = AutoModelForCausalLM.from_pretrained(name, dtype=torch.bfloat16).cuda().eval()
    t.requires_grad_(False)
    return t


@torch.no_grad()
def teacher_hidden(teacher, x):
    return teacher.get_decoder()(input_ids=x, use_cache=False).last_hidden_state


def total_steps(cfg):
    return cfg["steps"] or cfg["token_budget"] // (cfg["micro_batch"] * cfg["grad_accum"] * cfg["seq_len"])


def stream(tok, cfg, split):
    return PackedStream(tok, cfg["dataset"], cfg["text_field"], cfg["seq_len"], split, cfg["val_permille"],
                        cfg["shuffle_buffer"], cfg["seed"])


def precompute(cfg, tok, rows, cache_dir):
    teacher = load_teacher(cfg["teacher"])
    head, k = teacher.get_output_embeddings(), cfg["precompute_k"]
    w = TopKWriter(cache_dir, cfg["seq_len"], k, cfg["rows_per_shard"],
                   {"teacher": cfg["teacher"], "vocab": teacher.config.vocab_size, "dataset": cfg["dataset"],
                    "seed": cfg["seed"]})
    t0, done = time.perf_counter(), 0
    for batch in stream(tok, cfg, "train").batches(cfg["micro_batch"]):
        x = batch[:, :-1].cuda()
        with torch.autocast("cuda", dtype=torch.bfloat16):
            ht = teacher_hidden(teacher, x)
            val, idx = head(ht).topk(k, dim=-1)
        w.add(batch, idx, val)
        done += batch.shape[0]
        if done >= rows:
            break
    w.close()
    tps = done * cfg["seq_len"] / (time.perf_counter() - t0)
    print(json.dumps({"precomputed_rows": done, "teacher_tok_per_s": round(tps), "dir": str(cache_dir),
                      "bytes_per_token": 8 * k + 4, "peak_alloc_gb": round(torch.cuda.max_memory_allocated() / 2**30, 2)}))


@torch.no_grad()
def validate(student, teacher, val_batches, cfg):
    student.eval()
    kd_t = ce_t = 0.0
    for batch in val_batches:
        x, y = batch[:, :-1].cuda(), batch[:, 1:].cuda()
        with torch.autocast("cuda", dtype=torch.bfloat16):
            h = student.model(x).last_hidden_state
            if teacher is not None:
                _, kd, ce = distill_loss(student.lm_head, h, y, cfg, teacher.get_output_embeddings(),
                                         teacher_hidden(teacher, x))
            else:
                kd, ce = None, F.cross_entropy(student.lm_head(h).float().flatten(0, 1), y.flatten())
        kd_t, ce_t = kd_t + (kd.item() if kd is not None else 0.0), ce_t + ce.item()
    student.train()
    n = len(val_batches)
    # -- no teacher when training from shards, so validation is CE only
    return {"val_kd": round(kd_t / n, 4), "val_ce": round(ce_t / n, 4)} if teacher else {"val_ce": round(ce_t / n, 4)}


def train(cfg, tok, out, resume, stop_at, cache_dir):
    torch.manual_seed(cfg["seed"])
    teacher = None if cache_dir else load_teacher(cfg["teacher"])
    vocab = teacher.config.vocab_size if teacher else json.loads((Path(cache_dir) / "meta.json").read_text())["vocab"]
    student = build(cfg["model"], vocab).cuda().train()
    if cfg["checkpointing"]:
        student.gradient_checkpointing_enable({"use_reentrant": False})
    opt = make_optimizer(student, cfg)
    data = TopKShards(cache_dir) if cache_dir else stream(tok, cfg, "train")
    val_batches = [b for _, b in zip(range(cfg["val_batches"]), stream(tok, cfg, "val").batches(cfg["micro_batch"]))]
    step, total = 0, total_steps(cfg)
    if resume:
        st = torch.load(out / "state.pt", weights_only=False)
        student.load_state_dict(st["model"])
        opt.load_state_dict(st["opt"])
        data.load_state_dict(st["data"])
        torch.set_rng_state(st["rng"])
        step = st["step"]
    stop = min(stop_at or total, total)
    total_params, emb = count(student)
    print(json.dumps({"params_m": round(total_params / 1e6, 1), "embedding_share": round(emb / total_params, 3),
                      "total_steps": total, "start": step, "stop": stop,
                      "tokens_per_step": cfg["micro_batch"] * cfg["grad_accum"] * cfg["seq_len"]}))
    t_head = teacher.get_output_embeddings() if teacher else None
    batches = data.batches(cfg["micro_batch"])
    log = (out / "metrics.jsonl").open("a")
    torch.cuda.reset_peak_memory_stats()
    while step < stop:
        t0 = time.perf_counter()
        for g in opt.param_groups:
            g["lr"] = lr_at(step, cfg, total)
        kd_acc = ce_acc = 0.0
        for _ in range(cfg["grad_accum"]):
            b = next(batches)
            if cache_dir:
                ids, idx, val = (t.cuda() for t in b)
                x, y, ht, ti, tv = ids[:, :-1], ids[:, 1:], None, idx, val
            else:
                ids = b.cuda()
                x, y, ti, tv = ids[:, :-1], ids[:, 1:], None, None
            with torch.autocast("cuda", dtype=torch.bfloat16):
                if teacher:
                    ht = teacher_hidden(teacher, x)
                h = student.model(x).last_hidden_state
                loss, kd, ce = distill_loss(student.lm_head, h, y, cfg, t_head, ht, ti, tv)
            (loss / cfg["grad_accum"]).backward()
            kd_acc, ce_acc = kd_acc + kd.item() / cfg["grad_accum"], ce_acc + ce.item() / cfg["grad_accum"]
        gn = torch.nn.utils.clip_grad_norm_(student.parameters(), cfg["grad_clip"]).item()
        opt.step()
        opt.zero_grad(set_to_none=True)
        torch.cuda.synchronize()
        dt = time.perf_counter() - t0
        step += 1
        rec = {"step": step, "kd": round(kd_acc, 4), "ce": round(ce_acc, 4), "grad_norm": round(gn, 3),
               "lr": lr_at(step - 1, cfg, total), "step_s": round(dt, 3),
               "tok_per_s": round(cfg["micro_batch"] * cfg["grad_accum"] * cfg["seq_len"] / dt),
               "peak_alloc_gb": round(torch.cuda.max_memory_allocated() / 2**30, 2),
               "peak_reserved_gb": round(torch.cuda.max_memory_reserved() / 2**30, 2)}
        if val_batches and cfg["eval_every"] and (step % cfg["eval_every"] == 0 or step == stop):
            rec.update(validate(student, teacher, val_batches, cfg))
        print(json.dumps(rec), flush=True)
        log.write(json.dumps(rec) + "\n")
        log.flush()
        if step % cfg["save_every"] == 0 or step == stop:
            save(student, opt, data, step, out)


def save(student, opt, data, step, out):
    tmp = out / "state.pt.tmp"
    torch.save({"model": student.state_dict(), "opt": opt.state_dict(), "data": data.state_dict(),
                "rng": torch.get_rng_state(), "step": step}, tmp)
    tmp.replace(out / "state.pt")
    student.save_pretrained(out / "ckpt")
    print(json.dumps({"saved_step": step, "dir": str(out)}), flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("config")
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--stop-at", type=int)
    ap.add_argument("--teacher-cache", type=Path)
    ap.add_argument("--precompute", type=int, metavar="ROWS")
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "config.json").write_text(json.dumps(cfg, indent=2))
    tok = AutoTokenizer.from_pretrained(cfg["teacher"])
    if args.precompute:
        precompute(cfg, tok, args.precompute, args.teacher_cache)
    else:
        train(cfg, tok, args.out, args.resume, args.stop_at, args.teacher_cache)
