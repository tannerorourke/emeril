"""SessionEnd: post the close event with the transcript path; the summary is the service's job.

Wired in hooks/hooks.json. Claude Code gives SessionEnd hooks 1.5 s, so the call times out at 1.0 s.
"""
import common

ev = common.start()
common.post("close", {"session": ev["session_id"], "transcript_path": ev["transcript_path"],
                      "project": common.project(ev["cwd"])}, 1.0)
