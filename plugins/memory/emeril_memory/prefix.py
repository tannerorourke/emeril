"""memory_open: assemble the session prefix from the stores, frozen per session for the service's lifetime.

Used by: service.py (memory_open)
  core_memories    active constant-shape records at maturity 1.0
  open_loops       open intentions, and open triggers whose ramp has begun; stale past stale_after_days
                   (intentions) or past the grace window (triggers)
  recent_sessions  sessions closed inside summary_window_days that carry a summary
  active_tasks, entities  from records encoded in those sessions
  open_sessions    sessions not closed, other than this one
Token target 1500, cap 2500; over the cap the oldest summaries drop first, never loops or core.
"""
import json
from datetime import timedelta

from emeril_memory.priors import shape
from emeril_memory.store import days, iso, now, ntok, parse_ts, tokens

CAP = 2500


def _loops(store, t):
    out = []
    rows = store.q(
        """SELECT id, body->>'description', lifecycle, valid_from, body->'relevance_profile'
           FROM records WHERE status = 'active' AND resolution = 'open'
             AND lifecycle IN ('open_intention', 'trigger_event')
           ORDER BY valid_from, id"""
    )
    for rid, desc, lifecycle, valid_from, prof in rows:
        if lifecycle == "open_intention":
            stale = days(t - valid_from) > prof.get("stale_after_days", 90)
        else:
            if shape({"profile": prof, "resolution": "open"}, t) == 0 and t < parse_ts(prof["cue_at"]):
                continue
            stale = days(t - parse_ts(prof["cue_at"])) > prof.get("grace_days", 7)
        out.append({"id": rid, "description": desc, "lifecycle": lifecycle, "stale": stale})
    return out


def assemble(store, session):
    t = now()
    window = timedelta(days=store.prof["summary_window_days"])
    core = [
        {"id": rid, "description": d}
        for rid, d in store.q(
            """SELECT id, body->>'description' FROM records
               WHERE status = 'active' AND maturity >= 1.0 AND body->'relevance_profile'->>'shape' = 'constant'
               ORDER BY activation_value DESC, id"""
        )
    ]
    recent = [
        {"session": sid, "project": proj, "closed_at": iso(closed), "summary": summary}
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
        "core_memories": core,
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
    prefix["token_count"] = tokens(json.dumps(prefix))
    return prefix


def memory_open(store, req):
    session = req["session"]
    if session not in store.prefixes:
        store.prefixes[session] = assemble(store, session)
        store.projects[session] = req.get("project")
    return {"schema_version": 1, "session": session, "prefix": store.prefixes[session]}
