"""Stop: quick consolidation from the reply, and re-arm the session's summary timer.

Wired in hooks/hooks.json.
"""
import common

ev = common.start()
common.post("stop", {"session": ev["session_id"], "last_assistant_message": ev.get("last_assistant_message") or "",
                     "transcript_path": ev["transcript_path"]}, 0.9)
