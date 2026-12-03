"""Hook routes: POST /hook/<event> beside /mcp, JSON in and out, for hooks that use plain urllib.

Used by: service.py; the scripts in scripts/hooks/ are the callers
  session_start  {session, project?, host?, transcript_path?}  register, memory_open -> {text} (the prefix; with
                 profile key rerank true and the sidecar's reranker not loaded, DEGRADED is its first line)
  prompt         {session, prompt, project?, host?, budget_class?, transcript_path?}  heartbeat, memory_recall
                 -> {text} (the recalled block, empty when nothing clears the floor)
  read           {session, path}  full Read of a corpus path -> {records}
  stop           {session, last_assistant_message, transcript_path?}  candidates, re-arm, keep the reply's
                 tail for the next prompt's cue -> {candidates}
  close          {session, transcript_path?, project?, host?}  memory_close -> the tool response
Each route calls the functions the tools use. Writes hold the store lock; recall, the read path, does not.
A failed store connection answers 503.
Each call logs 'hook <event> <ms> ms (waited <ms> ms)', the wait being time queued for the lock.
"""
import time

import anyio
import psycopg
from starlette.responses import JSONResponse
from starlette.routing import Route

from emeril_memory import recall, sessions, sidecar

HOST = "claude-code"
# -- recall adds nothing new while the reranker is down; saying so keeps a quiet memory from reading as an empty one
DEGRADED = "Emeril memory is degraded: the reranker did not answer, so no new memory is recalled."


def render_prefix(p):
    out = ["Emeril memory prefix (frozen for this session)"]
    if p["core_memories"]:
        out += ["Core:"] + [f"- {m['description']}" for m in p["core_memories"]]
    if p["open_loops"]:
        out += ["Open loops:"] + [f"- {m['description']}{' (stale)' if m['stale'] else ''}" for m in p["open_loops"]]
    if p["recent_sessions"]:
        out += ["Recent sessions:"] + [
            f"- {s['project'] or 'no project'}, closed {s['closed_at']}: {s['summary']}" for s in p["recent_sessions"]]
    if p["active_tasks"]:
        out.append("Active tasks: " + "; ".join(p["active_tasks"]))
    if p["entities"]:
        out.append("Entities: " + ", ".join(p["entities"]))
    if p["open_sessions"]:
        out.append("Open sessions: " + ", ".join(f"{s['session']} ({s['project'] or 'no project'})" for s in p["open_sessions"]))
    out.append(f"Last consolidation: {p['last_consolidation'] or 'never'}")
    return "\n".join(out)


def render_recall(resp):
    if not resp["records"]:
        return ""
    out = ["Emeril recalled memory (matched on this prompt; may be irrelevant, ignore what is)"]
    for r in resp["records"]:
        out.append(f"- [{r['id']}] {r['description']}")
        if r["details"]:
            out.append(f"  {r['details']}")
    return "\n".join(out)


def session_start(store, body):
    sessions.register(store, body["session"], body.get("host", HOST), body.get("project"), body.get("transcript_path"))
    resp = sessions.open_session(store, {"schema_version": 1, "session": body["session"],
                                **({"project": body["project"]} if body.get("project") else {})})
    text = render_prefix(resp["prefix"])
    if store.prof["rerank"] and not sidecar.reranker_ready(store):
        text = f"{DEGRADED}\n{text}"
    return {"text": text}


def prompt(store, body):
    session = body["session"]
    with store.lock:
        sessions.register(store, session, body.get("host", HOST), body.get("project"), body.get("transcript_path"))
    if not body["prompt"].strip():
        return {"text": ""}
    req = {"schema_version": 1, "cue": body["prompt"], "budget_class": body.get("budget_class", "M"), "session": session}
    if body.get("project"):
        req["project"] = body["project"]
    return {"text": render_recall(recall.recall(store, req))}


def read(store, body):
    return {"records": sessions.log_read(store, body["path"])}


def stop(store, body):
    n = sessions.candidates(store, body["session"], body["last_assistant_message"])
    # -- kept for the next prompt's cue; only the tail recall reads, and only in memory
    store.replies[body["session"]] = body["last_assistant_message"][-recall.REPLY_TAIL:]
    sessions.rearm(store, body["session"], body.get("transcript_path"))
    return {"candidates": n}


def close(store, body):
    sessions.register(store, body["session"], body.get("host", HOST), body.get("project"), body.get("transcript_path"))
    out, _ = sessions.close(store, {"session": body["session"], "transcript_path": body.get("transcript_path")})
    return out


ROUTES = {"session_start": session_start, "prompt": prompt, "read": read, "stop": stop, "close": close}
# -- prompt takes the lock itself, around its one write
LOCKED = {"session_start", "read", "stop", "close"}


def routes(store):
    def make(event):
        async def endpoint(request):
            body = await request.json()
            t0 = time.perf_counter()

            def run():
                if event not in LOCKED:
                    return time.perf_counter(), ROUTES[event](store, body)
                with store.lock:
                    return time.perf_counter(), ROUTES[event](store, body)

            try:
                started, out = await anyio.to_thread.run_sync(run)
            except psycopg.OperationalError as e:
                print(f"hook {event} store connection failed: {e}", flush=True)
                return JSONResponse({"error": "the store did not answer"}, status_code=503)
            print(f"hook {event} {(time.perf_counter() - t0) * 1000:.1f} ms (waited {(started - t0) * 1000:.1f} ms)",
                  flush=True)
            return JSONResponse(out)
        return endpoint

    return [Route(f"/hook/{e}", make(e), methods=["POST"]) for e in ROUTES]
