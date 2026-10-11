# Speculative-decoding draft model

A from-scratch decoder distilled from `Qwen/Qwen2.5-Coder-1.5B` on public code, measured by acceptance rate and wall-clock speedup when it drafts for that target under Hugging Face assisted generation. Everything runs on one 8 GB Ampere GPU in bf16.

- `model.py`: LLaMA-style decoder (pre-norm RMSNorm, RoPE, SwiGLU, QK-norm, tied embeddings) as a `PreTrainedModel` with `GenerationMixin` and a `DynamicCache`, so `generate(assistant_model=...)` accepts it.
- `data.py`: streams `codeparrot/codeparrot-clean`, tokenizes with the target's tokenizer, packs rows joined by EOS; train and validation split by content hash. Also the shard format for precomputed teacher top-k logits.
- `distill.py`: KL on temperature-softened logits (full vocabulary or teacher top-k) plus next-token CE, resumable.
- `evaluate.py`: target alone versus target plus draft on HumanEval prompts.
- `configs/`: `smoke.json` (minutes, pipeline check) and `full.json` (the training run). Each run copies its config into its output directory.

## Tokenizer and vocabulary

The draft uses the target's tokenizer and its padded vocabulary of 151,936. Logit distillation needs one vocabulary on both sides, and standard assisted generation verifies draft token ids directly against the target, which `generate()` enforces by comparing `config.vocab_size` of the two models.

transformers 5.19 also ships universal assisted decoding (`generate(assistant_model=..., tokenizer=..., assistant_tokenizer=...)`), which drafts in another tokenizer and re-tokenizes the draft text into the target's ids every step. A draft with its own code BPE could then train only on teacher-generated text (sequence-level distillation), since its logits cannot be compared with the target's. That route pays a decode and re-encode per step and loses acceptance at every token boundary the two tokenizers split differently.

The shared vocabulary costs parameters. Tied embeddings at 151,936 x 1024 are 155.6M of the full preset's 232.7M (66.9%).

## Model size

`python model.py` prints the presets:

| preset | layers x width | params | embedding share |
| --- | --- | --- | --- |
| `full` | 6 x 1024, 16 heads, SwiGLU 2816 | 232.7M | 66.9% |
| `deep` | 12 x 768, 12 heads, SwiGLU 2048 | 201.6M | 57.9% |
| `smoke` | 2 x 128 | 19.9M | 97.9% |

Batch-1 decoding in eager PyTorch is bound by per-layer overhead, so a draft step costs roughly in proportion to depth. On an RTX 3070 under WSL a cached single-token forward took 1.7 to 1.9 ms per layer for both the 28-layer target and the drafts, giving the 12-layer `deep` preset about 0.44 of the target's step cost and the 6-layer `full` about 0.23. `deep` stays for comparison.

## Recipe

**Install.** Python 3.13 (tested), a CUDA GPU with bf16 (Ampere or newer), and about 70 GB of free disk only if precomputing teacher logits for the full budget.

```
pip install -r requirements.txt
python model.py --check-generate
```

The check confirms the cached `generate()` path matches uncached greedy decoding and that multi-token appends to a warm cache match a full forward, which is the path assisted generation takes after a rejected draft.

**Data.** Nothing to download ahead: `distill.py` streams the dataset and pulls the teacher (about 3 GB) on first use. `python data.py --tokenizer Qwen/Qwen2.5-Coder-1.5B --dataset codeparrot/codeparrot-clean` prints packed rows.

**Smoke run.** Proves the pipeline in a few minutes against the real teacher:

```
python distill.py configs/smoke.json --out runs/smoke --stop-at 30
python distill.py configs/smoke.json --out runs/smoke --resume
python evaluate.py --draft runs/smoke/ckpt --n-prompts 4 --max-new-tokens 64 --assistant-tokens 3 5
```

Pass: KD and CE fall over the first 30 steps, the resumed run continues the learning-rate schedule from step 31 and writes step 40, and `evaluate.py` prints a report. A smoke draft accepts almost nothing and slows the target down.

**Distill.** `configs/full.json` trains `full` on a 500M-token budget: sequences of 1024, micro-batch 2, accumulation 16 (32,768 tokens per step, 15,258 steps), AdamW 8-bit, cosine schedule from 1e-3, temperature 2, loss 0.9 KD + 0.1 CE.

```
python distill.py configs/full.json --out runs/full
python distill.py configs/full.json --out runs/full --resume
```

`state.pt` and `ckpt/` are rewritten every 500 steps (16M tokens). Resume restores weights, optimizer, data stream position, and RNG; examples sitting in the dataset's shuffle buffer at save time are skipped on resume.

Memory with the teacher online: the teacher in bf16 (2.9 GiB), the student in fp32 with gradients (1.7 GiB), 8-bit Adam state (0.4 GiB), and the loss computed in chunks of 128 positions under activation checkpointing so no full positions-by-vocabulary tensor is held. Peak allocation is about 6.3 GiB, and on an 8 GB card that also drives a display the headroom is a few hundred MB. Plain fp32 AdamW does not fit beside the teacher.

**Precomputed teacher (optional).** Writes the teacher's top-k logits once, then trains without the teacher on the GPU:

```
python distill.py configs/full.json --out runs/full_topk --precompute 488282 --teacher-cache cache/topk16
python distill.py configs/full.json --out runs/full_topk --teacher-cache cache/topk16
```

Set `top_k` in the config to at most the stored `precompute_k` before the second command. Storage is `8k + 4` bytes per token, 132 bytes at k = 16, so 66 GB per 500M tokens. Training from shards peaks near 3.4 GiB. The teacher pass costs about as long as the training pass, so this pays only when one cache feeds several student runs. Top-k KD drops the teacher's tail beyond k, and its loss value is on a different scale from full-vocabulary KD.

**Evaluate.**

```
python evaluate.py --draft runs/full/ckpt --n-prompts 164 --assistant-tokens 3 5 8 --json runs/full/eval.json
```

## Measurement protocol

- Prompts: the 164 HumanEval prompts (`openai/openai_humaneval`, test split), in dataset order, first `--n-prompts`.
- Decoding: greedy, batch 1, `max_new_tokens` 128, target and draft in bf16 on one GPU. Each prompt runs the target alone, then the target with the draft. One warm-up prompt runs before timing.
- Draft length: `num_assistant_tokens` fixed per run, schedule `constant`, `assistant_confidence_threshold` 0, so every step drafts exactly k tokens. transformers defaults would otherwise stop drafting early on low draft confidence and adapt that threshold during the run.
- Counting: forward hooks on both models. A target forward is one verification step; a draft forward is one drafted token. Accepted tokens = new tokens minus verification steps, since each step keeps the accepted run plus one target token.
- Reported per k: tokens/s for each path, speedup (ratio of the two), acceptance rate (accepted / drafted), mean accepted tokens per step, tokens per target forward, and how many prompts produced identical output both ways. Greedy assisted decoding is lossless in exact arithmetic; in bf16, verifying several positions at once can flip a near-tied argmax, so an occasional mismatch is expected.
- Also reported: ms per cached decode token for each model and their ratio c. For per-token acceptance a and k drafted tokens, the expected speedup is (1 - a^(k+1)) / ((1 - a)(ck + 1)). Hugging Face's assisted loop adds a fixed cost per step (each draft round is a full `generate()` call), so measured speedup sits below that bound.
- Timings on a GPU that also drives a desktop vary by tens of percent between runs; report the full prompt set and repeat runs.
