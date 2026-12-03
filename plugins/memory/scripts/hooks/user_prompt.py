"""UserPromptSubmit: heartbeat, recall for the prompt, add the block as additionalContext.

Wired in hooks/hooks.json. Env EMERIL_BUDGET_CLASS (0, S, M, L) sets the session's class; default M.
"""
import json
import os

import common

ev = common.start()
body = {"session": ev["session_id"], "prompt": ev["prompt"], "project": common.project(ev["cwd"]),
        "transcript_path": ev["transcript_path"]}
if os.environ.get("EMERIL_BUDGET_CLASS"):
    body["budget_class"] = os.environ["EMERIL_BUDGET_CLASS"]
out = common.post("prompt", body, 1.5)
if out and out["text"]:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": out["text"]}}))
