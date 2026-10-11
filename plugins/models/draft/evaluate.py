"""Speculative-decoding benchmark: the target alone versus the target with the draft under Hugging Face assisted
generation, greedy, batch 1, on HumanEval prompts (public, fixed order).

  python evaluate.py --draft RUN/ckpt                              first 20 prompts, 128 new tokens, 5 assistant tokens
  python evaluate.py --draft RUN/ckpt --assistant-tokens 3 5 8     sweep the draft length
  python evaluate.py --draft RUN/ckpt --n-prompts 164 --json OUT   full prompt set, write the report

Counted with forward hooks: one target forward is one verification step, one draft forward is one drafted token.
accepted = new tokens - target forwards (each step adds the accepted run plus one target token).
cost_ratio = draft / target ms per cached decode token; with acceptance a and k drafted tokens the expected
speedup is (1 - a^(k+1)) / ((1 - a)(cost_ratio * k + 1)).
"""
import argparse
import json
import time
from pathlib import Path

import torch
from datasets import load_dataset
from transformers import AutoModelForCausalLM, AutoTokenizer, DynamicCache

from model import DraftForCausalLM


class Counter:
    def __init__(self, module):
        self.n = 0
        self.handle = module.register_forward_hook(self.hit)

    def hit(self, *_):
        self.n += 1


def timed(fn):
    torch.cuda.synchronize()
    t0 = time.perf_counter()
    out = fn()
    torch.cuda.synchronize()
    return out, time.perf_counter() - t0


@torch.no_grad()
def ms_per_token(model, n=64):
    # -- one cached single-token forward, the unit cost of a draft step and of plain decoding
    ids = torch.randint(0, 1000, (1, 200), device="cuda")
    cache = DynamicCache(config=model.config)
    model(ids, past_key_values=cache, use_cache=True)
    for _ in range(8):
        model(ids[:, -1:], past_key_values=cache, use_cache=True)
    _, t = timed(lambda: [model(ids[:, -1:], past_key_values=cache, use_cache=True) for _ in range(n)])
    return 1000 * t / n


def run(target, draft, tok, prompts, max_new, k):
    draft.generation_config.num_assistant_tokens = k
    draft.generation_config.num_assistant_tokens_schedule = "constant"
    # -- 0 disables the confidence early-exit and its threshold adaptation, so every step drafts exactly k
    draft.generation_config.assistant_confidence_threshold = 0.0
    t_fwd, d_fwd = Counter(target), Counter(draft)
    gen = dict(max_new_tokens=max_new, do_sample=False, pad_token_id=tok.eos_token_id)
    agg = dict(new_base=0, new_spec=0, t_base=0.0, t_spec=0.0, steps=0, drafted=0, identical=0)
    for p in prompts:
        ids = tok(p, return_tensors="pt").input_ids.cuda()
        base, tb = timed(lambda: target.generate(ids, **gen))
        t0, d0 = t_fwd.n, d_fwd.n
        spec, ts = timed(lambda: target.generate(ids, assistant_model=draft, **gen))
        n_spec = spec.shape[1] - ids.shape[1]
        agg["new_base"] += base.shape[1] - ids.shape[1]
        agg["new_spec"] += n_spec
        agg["t_base"] += tb
        agg["t_spec"] += ts
        agg["steps"] += t_fwd.n - t0
        agg["drafted"] += d_fwd.n - d0
        agg["identical"] += int(torch.equal(base, spec))
    t_fwd.handle.remove()
    d_fwd.handle.remove()
    accepted = agg["new_spec"] - agg["steps"]
    return {
        "num_assistant_tokens": k,
        "prompts": len(prompts),
        "max_new_tokens": max_new,
        "tok_per_s_target": round(agg["new_base"] / agg["t_base"], 2),
        "tok_per_s_assisted": round(agg["new_spec"] / agg["t_spec"], 2),
        "speedup": round((agg["new_spec"] / agg["t_spec"]) / (agg["new_base"] / agg["t_base"]), 3),
        "acceptance_rate": round(accepted / agg["drafted"], 4),
        "mean_accepted_per_step": round(accepted / agg["steps"], 3),
        "tokens_per_target_forward": round(agg["new_spec"] / agg["steps"], 3),
        "drafted": agg["drafted"],
        "verify_steps": agg["steps"],
        "outputs_identical": f"{agg['identical']}/{len(prompts)}",
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--draft", required=True)
    ap.add_argument("--target", default="Qwen/Qwen2.5-Coder-1.5B")
    ap.add_argument("--n-prompts", type=int, default=20)
    ap.add_argument("--max-new-tokens", type=int, default=128)
    ap.add_argument("--assistant-tokens", type=int, nargs="+", default=[5])
    ap.add_argument("--json", type=Path)
    args = ap.parse_args()
    torch.manual_seed(0)
    tok = AutoTokenizer.from_pretrained(args.target)
    target = AutoModelForCausalLM.from_pretrained(args.target, dtype=torch.bfloat16).cuda().eval()
    draft = DraftForCausalLM.from_pretrained(args.draft, dtype=torch.bfloat16).cuda().eval()
    prompts = load_dataset("openai/openai_humaneval", split="test")["prompt"][:args.n_prompts]
    # -- warm both paths so CUDA init and kernel selection stay out of the timings
    run(target, draft, tok, prompts[:1], 16, args.assistant_tokens[0])
    t_ms, d_ms = ms_per_token(target), ms_per_token(draft)
    report = {"target": args.target, "draft": args.draft, "gpu": torch.cuda.get_device_name(),
              "ms_per_token_target": round(t_ms, 2), "ms_per_token_draft": round(d_ms, 2),
              "cost_ratio": round(d_ms / t_ms, 3),
              "results": [run(target, draft, tok, prompts, args.max_new_tokens, k) for k in args.assistant_tokens]}
    print(json.dumps(report, indent=2))
    if args.json:
        args.json.write_text(json.dumps(report, indent=2))
