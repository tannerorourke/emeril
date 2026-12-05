"""SessionStart: register the session and print the frozen prefix (stdout becomes context).

Wired in hooks/hooks.json. A failed call prints the down line, the cached standing rules, and the spool path instead.
"""
import common

ev = common.start()
name = common.project(ev["cwd"])
out, failure = common.call("session_start", {"session": ev["session_id"], "project": name,
                                             "transcript_path": ev["transcript_path"]}, 5)
if failure:
    print("\n".join(common.down_lines(failure, name)))
elif out:
    print(out["text"])
    common.save_core(name, out["text"])
