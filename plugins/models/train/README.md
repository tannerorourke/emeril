# Trainers for the three judgment models

Order: classifier, gate, predictor. Labels for the classifier accumulate fastest and its win is cheapest to measure; the predictor trains on the gate's negatives.

Nothing here has been run on real data. The data thresholds are not met; each trainer refuses to train below them (exit 1, counts on stderr). `--force-fixture` overrides the refusal and exists for the synthetic test world only.

## Thresholds

| Model | Needed before a first run |
|---|---|
| classifier | 500 typed records, at least 40 per lifecycle type |
| gate | 2,000 judge-labelled injections, at least 100 harmful (synthetic counted) |
| predictor | same as the gate |

The counts come from the exported features, after `--exclude-split` is applied. `scripts/export_features.py` prints the same numbers.

## Two paths

| Model | Default | Other | Why |
|---|---|---|---|
| classifier | `emb`: MLP over the exported record embedding, type head plus shape head | `text`: fine-tuned `bge-small-en-v1.5`, CLS pooled, same two heads | the head trains in seconds from the jsonl with no store access; fine-tune only if it misses agreement 0.85 |
| gate | `emb`: MLP over cue, prefix, cue*prefix | none | the input is two pooled vectors and the output four classes; a text encoder is not tried until this head misses the 15 percent margin |
| predictor | `emb`: MLP over cue, record, cue*record, abs difference | `text`: cross-encoder on the (cue, description) pair | the plan names a cross-encoder; the head is the cheap first model and a bi-encoder interaction, not full cross attention. Move to `text` when the head misses 0.05 nDCG |

The `text` path reads cue text, record descriptions, and record details from the live stores at train and predict time, on this machine only. Text is held in memory, never written, never printed, and never enters the checkpoint. Run it with the export's store reachable (same environment as `export_features.py`).

Gate cost: the budget class is the smallest class whose cumulative probability reaches `tau`; `tau` is chosen on held-out sessions to maximize utilized-per-injected subject to the retention floor, 0.8 when too few sessions to hold out.

Predictor score: expected gain over utilized/inert/harmful (2/1/0), scaled to 0..1. From ten prior injections it is averaged 50/50 with `(utilized + 1) / (injections + 2)`. Below ten it is the model alone.

## Train and evaluate once data exists

```
python3 scripts/export_features.py --out FEATURES --exclude-split SPLIT
python3 train/classifier.py train --features FEATURES --out classifier.pt --exclude-split SPLIT
python3 train/classifier.py predict --ckpt classifier.pt --split SPLIT --out classifier.jsonl
python3 scripts/eval.py --model classifier --split SPLIT --predictions classifier.jsonl
```

Same shape for `gate.py` (predictions `{turn_id, budget_class}`) and `predictor.py` (`{injection_id, score}`). Add `--path text` to the classifier or predictor to fine-tune. GPU or heavy runs:

```
systemd-run --user --scope -p MemoryMax=18G -p MemorySwapMax=2G choom -n 1000 -- python3 train/predictor.py train ... --path text
```

Training holds out 10 percent of sessions (records for the classifier) and prints a validation metric. That is not the shipping number; `scripts/eval.py` on the frozen split is.

## Checkpoint and loader

One torch file per model: config, weights, embedder id and query prefix. Loading uses `weights_only=True`.

```
classifier.load(ckpt)(description, details=None, embedding=None) -> {label, probs, shape}
gate.load(ckpt)(cue, prefix_summaries, cue_embedding=None, prefix_embedding=None) -> {budget_class, probs}
predictor.load(ckpt)(cue, records, cue_embedding=None) -> [score]    # records: {description, prior_injections, prior_utilized, embedding}
```

Callables run on CPU. On the `emb` path, passing embeddings skips the embedder; recall already holds the cue embedding and the stored record embeddings.

## Inference timing

`predict` reports CPU milliseconds per candidate on placeholder strings, in two lines on the `emb` path: head only (embeddings given) and end to end (text in, bge-small embedding included). The `text` path has only the end-to-end line. `--threads` (default 4) sets torch threads. The budget is 20 ms. Timing on a shared machine is noisy; rerun on an idle one before recording a number.
