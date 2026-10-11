"""PostToolUse (matcher Read): log a full read of a file for access.total.

Wired in hooks/hooks.json. A read with offset or limit is partial and not logged.
"""
import common

ev = common.start()
args = ev["tool_input"]
if "offset" not in args and "limit" not in args:
    common.post("read", {"session": ev["session_id"], "path": args["file_path"]}, 0.9)
