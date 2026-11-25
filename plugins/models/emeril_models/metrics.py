# Purpose: metrics for the three models: gate budget simulation, nDCG@5, macro-F1.
# Commands: none (imported by harness.py)
import math

from emeril_models import constants as C


def simulate(items, cls):
    """Tokens injected and utilized if recall's greedy fill had run under budget class cls over the logged order."""
    if C.BUDGET[cls] == 0:
        return 0, 0
    used = util = n = 0
    for it in items:
        if n == C.MAX_RECORDS:
            break
        if used + it["tokens"] > C.BUDGET[cls]:
            continue
        used += it["tokens"]
        n += 1
        util += it["tokens"] if it["label"] == "utilized" else 0
    return used, util


def gate_score(turns, choice):
    """Utilized tokens per injected token, and the share of all logged utilized tokens still delivered."""
    inj = util = 0
    for t in turns:
        i, u = simulate(t["items"], choice[t["turn_id"]])
        inj, util = inj + i, util + u
    logged = sum(t["utilized_tokens"] for t in turns)
    return dict(ratio=util / inj if inj else 0.0, retention=util / logged if logged else 0.0, injected=inj, utilized=util)


def calibration(turns, choice):
    """Per chosen class: turns, exact match with the target class, over- and under-budget share, realized ratio."""
    rank = {k: i for i, k in enumerate(C.CLASSES)}
    rows = []
    for c in C.CLASSES:
        ts = [t for t in turns if choice[t["turn_id"]] == c]
        if not ts:
            continue
        diff = [rank[c] - rank[t["target_class"]] for t in ts]
        rows.append(dict(cls=c, n=len(ts), match=sum(d == 0 for d in diff) / len(ts), over=sum(d > 0 for d in diff) / len(ts),
                         under=sum(d < 0 for d in diff) / len(ts), **gate_score(ts, choice)))
    return rows


def ndcg(gains, k=C.NDCG_K):
    dcg = sum(g / math.log2(i + 2) for i, g in enumerate(gains[:k]))
    ideal = sum(g / math.log2(i + 2) for i, g in enumerate(sorted(gains, reverse=True)[:k]))
    return dcg / ideal


def mean_ndcg(rows, score):
    """Mean nDCG@5 over turns with at least two candidates and differing gains; ties keep logged order."""
    by_turn = {}
    for r in rows:
        by_turn.setdefault(r["turn_id"], []).append(r)
    vals = []
    for rs in by_turn.values():
        gains = [C.GAIN[r["label"]] for r in rs]
        if len(rs) < 2 or min(gains) == max(gains):
            continue
        ranked = sorted(rs, key=lambda r: -score[r["injection_id"]])
        vals.append(ndcg([C.GAIN[r["label"]] for r in ranked]))
    return (sum(vals) / len(vals) if vals else 0.0), len(vals), len(by_turn) - len(vals)


def macro_f1(truth, pred):
    f1s = []
    for c in C.LIFECYCLES:
        tp = sum(t == c and p == c for t, p in zip(truth, pred))
        fp = sum(t != c and p == c for t, p in zip(truth, pred))
        fn = sum(t == c and p != c for t, p in zip(truth, pred))
        if tp + fp + fn:
            f1s.append(2 * tp / (2 * tp + fp + fn))
    return sum(f1s) / len(f1s)
