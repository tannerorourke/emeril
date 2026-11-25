"""SessionStart: register the session and print the frozen prefix (stdout becomes context).

Wired in hooks/hooks.json. A failed call prints one down line instead.
"""
import common

ev = common.start()
out, failure = common.call("session_start", {"session": ev["session_id"], "project": common.project(ev["cwd"]),
                                             "transcript_path": ev["transcript_path"]}, 5)
if failure:
    print(common.down_line(failure))
elif out:
    print(out["text"])
