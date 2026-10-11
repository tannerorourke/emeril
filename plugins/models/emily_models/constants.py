# Purpose: labels, budget classes, thresholds, and shipping margins shared by export, splits, and eval.
# Commands: none (imported)

BUDGET = {"0": 0, "S": 300, "M": 800, "L": 1500}
CLASSES = list(BUDGET)
MAX_RECORDS = 8
BASELINE_CLASS = "M"

JUDGE_LABELS = ["utilized", "inert", "contaminating", "intrusive", "obstructive"]
HARM_MODES = ["intrusive", "contaminating", "obstructive"]
LIFECYCLES = ["durable_fact", "temporal_fact", "open_intention", "bounded_directive", "trigger_event"]

# -- data thresholds before a first training run
MIN_LABELLED = 2000
MIN_HARMFUL = 100
MIN_TYPED = 500
MIN_PER_TYPE = 40

# -- shipping margins
GATE_MARGIN = 0.15
GATE_SUFFICIENT = 0.6
GATE_RETENTION_FLOOR = 0.9
PREDICTOR_MARGIN = 0.05
CLASSIFIER_AGREEMENT = 0.85

# -- holdout and cue matching
HOLDOUT_DAYS = 14
CUE_WINDOW_SECONDS = 120
NDCG_K = 5
GAIN = {"utilized": 2, "inert": 1, "harmful": 0}

# -- classifier label sources; markers the memory layer is expected to write
UNTYPED_METHOD_PREFIX = "ingest-gist"
USER_RETYPE_METHOD = "user-retype"
SNOOZE_KEY = "snoozed_until"
