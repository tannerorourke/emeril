"""PreCompact: queue the session's summary now, while the transcript still holds the turns about to be compacted.

Wired in hooks/hooks.json. Prints nothing, so no text reaches the compaction summary.
"""
import common

ev = common.start()
common.post("compact", {"session": ev["session_id"], "transcript_path": ev["transcript_path"],
                        "project": common.project(ev["cwd"])}, 0.9)
