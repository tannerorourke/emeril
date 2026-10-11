"""The in-process heuristics the memory layer ships; recall and the models sidecar both call these.

Used by: recall.py, sidecar.py, models/sidecar/app.py
  injection_value  (utilized + 1) / (injections + 2)
  gate_class       the caller's requested budget class
  type_rule        lifecycle kept as given (default durable_fact), shape from the lifecycle's default
Consolidation typing is not a per-call function, so type_rule is only a stand-in for the typing endpoint.
"""

DEFAULT_LIFECYCLE = "durable_fact"
DEFAULT_SHAPE = {
    "durable_fact": "constant",
    "temporal_fact": "decay",
    "open_intention": "until_resolved",
    "bounded_directive": "windowed",
    "trigger_event": "trigger",
}


def injection_value(injections, utilized):
    return (utilized + 1) / (injections + 2)


def gate_class(requested):
    return requested


def type_rule(lifecycle=None, shape=None):
    lifecycle = lifecycle or DEFAULT_LIFECYCLE
    return {"lifecycle": lifecycle, "shape": shape or DEFAULT_SHAPE[lifecycle]}
