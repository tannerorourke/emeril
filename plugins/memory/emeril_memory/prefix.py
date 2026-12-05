"""memory_open: assemble the session prefix from the stores, frozen per session for the service's lifetime.

Used by: service.py (memory_open)
  core_memories    active constant-shape records at maturity 1.0
  open_loops       open intentions, and open triggers whose ramp has begun; stale past stale_after_days
                   (intentions) or past the grace window (triggers)
  recent_sessions  sessions closed inside summary_window_days that carry a summary
  active_tasks, entities  from records encoded in those sessions
  open_sessions    sessions not closed, other than this one
core_memories    the always-loaded items whose scope is none or the session's project
Token target 1500, cap 2500; over the cap the oldest summaries drop first, never loops or core.
The rendered block is also held to CHAR_CAP characters: the oldest summaries drop first, then the oldest
open loops, and core is never cut.
Each item carries its labels (labels.py); a recent session carries its age.
"""
import json
from datetime import timedelta

from emeril_memory import labels, render
from emeril_memory.priors import shape
from emeril_memory.store import iso, now, ntok, parse_ts, tokens

CAP = 2500
CHAR_CAP = 9000


def _predecessors(store, bodies):
    """Description of each body's predecessor, by predecessor id."""
    ids = [b["version"]["predecessor"] for b in bodies if (b.get("version") or {}).get("predecessor")]
    return dict(store.q("SELECT id, body->>'description' FROM records WHERE id = ANY(%s)", (ids,))) if ids else {}


def _loops(store, t):
    rows = store.q(
        """SELECT id, body, lifecycle, status, valid_from
           FROM records WHERE status = 'active' AND resolution = 'open'
             AND lifecycle IN ('open_intention', 'trigger_event')
           ORDER BY valid_from, id"""
    )
    pred = _predecessors(store, [r[1] for r in rows])
    out = []
    for rid, body, lifecycle, status, valid_from in rows:
        prof = body["relevance_profile"]
        if lifecycle == "trigger_event" and shape({"profile": prof, "resolution": "open"}, t) == 0 \
                and t < parse_ts(prof["cue_at"]):
            continue
        lab = labels.record_labels(body, lifecycle, status, valid_from, t,
                                   pred.get((body.get("version") or {}).get("predecessor")))
        out.append({"id": rid, "description": body["description"], "lifecycle": lifecycle, **lab})
    return out


def _core(store, t, project):
    rows = store.q(
        """SELECT id, body, lifecycle, status, valid_from FROM records
           WHERE status = 'active' AND maturity >= 1.0 AND body->'relevance_profile'->>'shape' = 'constant'
             AND (project IS NULL OR project = %s) AND (valid_until IS NULL OR valid_until > now())
           ORDER BY activation_value DESC, id""",
        (project,),
    )
    pred = _predecessors(store, [r[1] for r in rows])
    return [{"id": rid, "description": body["description"],
             **labels.record_labels(body, lifecycle, status, valid_from, t,
                                    pred.get((body.get("version") or {}).get("predecessor")))}
            for rid, body, lifecycle, status, valid_from in rows]


def cap_chars(prefix, version):
    """Drop the oldest summaries, then the oldest open loops, until the rendered block fits CHAR_CAP."""
    def size():
        return len(render.prefix(prefix, version))

    # -- recent_sessions is newest first and open_loops oldest first, so the oldest is last and first
    while size() > CHAR_CAP and prefix["recent_sessions"]:
        prefix["recent_sessions"].pop()
    while size() > CHAR_CAP and prefix["open_loops"]:
        prefix["open_loops"].pop(0)
    return prefix


def assemble(store, session, project=None):
    t = now()
    window = timedelta(days=store.prof["summary_window_days"])
    recent = [
        {"session": sid, "project": proj, "closed_at": iso(closed), "summary": summary,
         "age": labels.age(closed, t)}
        for sid, proj, closed, summary in store.q(
            """SELECT id, project, closed, summary FROM sessions
               WHERE closed >= %s AND summary IS NOT NULL ORDER BY closed DESC""",
            (t - window,),
        )
    ]
    tasks, entities = [], []
    for task, ents in store.q(
        """SELECT body->'encoding'->>'task', body->'encoding'->'entities' FROM records
           WHERE status = 'active' AND body->'encoding'->>'session' = ANY(%s) ORDER BY updated_at DESC""",
        ([r["session"] for r in recent],),
    ):
        if task and task not in tasks:
            tasks.append(task)
        entities += [e for e in ents if e not in entities]
    prefix = {
        "core_memories": _core(store, t, project),
        "open_loops": _loops(store, t),
        "recent_sessions": recent,
        "active_tasks": tasks,
        "entities": entities,
        "open_sessions": [
            {"session": sid, "project": proj}
            for sid, proj in store.q(
                "SELECT id, project FROM sessions WHERE closed IS NULL AND id <> %s ORDER BY started", (session,)
            )
        ],
        "last_consolidation": None,
        "token_count": 0,
    }
    # -- each summary is counted once and subtracted as it drops; recent_sessions is newest first, so pop()
    #    drops the oldest. The final count is exact.
    n = tokens(json.dumps(prefix))
    costs = ntok([json.dumps(r) for r in recent]) if recent else []
    while n > CAP and prefix["recent_sessions"]:
        prefix["recent_sessions"].pop()
        n -= costs.pop()
    cap_chars(prefix, store.prof["contract_version"])
    prefix["token_count"] = tokens(json.dumps(prefix))
    return prefix


def memory_open(store, req):
    session = req["session"]
    if session not in store.prefixes:
        store.prefixes[session] = assemble(store, session, req.get("project"))
        store.projects[session] = req.get("project")
    return {"schema_version": 1, "contract_version": store.prof["contract_version"], "session": session,
            "prefix": store.prefixes[session]}
