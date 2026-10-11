"""PreToolUse hook for Bash: restrict the verifier agent to test and lint commands.

Wired in hooks/hooks.json with matcher Bash. Reads hook JSON on stdin.
  verifier agent_type -> allow test/lint commands, deny everything else with a reason
  any other agent_type, or none -> no output, exit 0
"""
import json
import re
import sys
from pathlib import Path

VERIFIER = "executor:verifier"
SCRIPTS = Path(__file__).resolve().parent
ALLOWED = re.compile(
    r"^(pytest|python3? -m pytest|python3? -m unittest|ruff|mypy|flake8|npm test|make test)(\s|$)"
)
SHELL_META = re.compile(r"[;&|`$<>\n]")


def allowed(cmd: str) -> bool:
    cmd = cmd.strip()
    if SHELL_META.search(cmd):
        return False
    if ALLOWED.match(cmd):
        return True
    m = re.match(r"^python3?\s+(\S+)", cmd)
    return bool(m) and Path(m.group(1)).resolve().is_relative_to(SCRIPTS)


def main() -> None:
    event = json.load(sys.stdin)
    if event.get("agent_type") != VERIFIER:
        return
    cmd = event.get("tool_input", {}).get("command", "")
    if allowed(cmd):
        return
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": "verifier may run only test and lint commands (pytest, unittest, ruff, mypy, flake8, npm test, make test) or this plugin's scripts",
    }}))


if __name__ == "__main__":
    main()
