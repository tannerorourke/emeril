"""SessionStart: register the session and print the frozen prefix (stdout becomes context).

Wired in hooks/hooks.json.
"""
import common

ev = common.start()
out = common.post("session_start", {"session": ev["session_id"], "project": common.project(ev["cwd"]),
                                    "transcript_path": ev["transcript_path"]}, 5)
if out:
    print(out["text"])
