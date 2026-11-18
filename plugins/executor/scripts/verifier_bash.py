"""PreToolUse hook for Bash: hold each read-only agent between its floor and the ceiling.

Floor: what the role needs to do its job. Every read-only role reads git history; the
verifier also runs the project's test commands and this plugin's scripts. Extension: the
profile's 'agent_bash_allow' adds command prefixes per role. Ceiling: anything else, any
shell metacharacter, and any command that fails to parse is denied. Writers pass untouched.
Wired in hooks/hooks.json with matcher Bash; reads the hook event on stdin.
  python3 scripts/verifier_bash.py < event.json
"""
import json
import re
import shlex
import sys
from pathlib import Path

import emily_profile

READ_ONLY = {"executor:verifier", "executor:surveyor", "executor:critic"}
SCRIPTS = Path(__file__).resolve().parent
SHELL_META = re.compile(r"[;&|`$<>\n]")
GIT_FLOOR = {"status", "diff", "log", "show"}
# -- each writes a file or runs a configured program
GIT_DENY = ("--output", "--ext-diff", "--exec-path")


def starts_with(args: list[str], prefixes: list[str]) -> bool:
    return any(args[:len(p)] == p for p in map(shlex.split, prefixes))


def git_floor(args: list[str]) -> bool:
    args = args[1:]
    while args[:1] == ["--no-pager"] or (args[:1] == ["-C"] and len(args) > 1):
        args = args[2:] if args[0] == "-C" else args[1:]
    return (bool(args) and args[0] in GIT_FLOOR
            and not any(a.startswith(GIT_DENY) for a in args[1:]))


def plugin_script(args: list[str]) -> bool:
    return (len(args) > 1 and re.fullmatch(r"python3?", args[0]) is not None
            and Path(args[1]).resolve().is_relative_to(SCRIPTS))


def allowed(role: str, cmd: str, profile: dict) -> bool:
    if SHELL_META.search(cmd):
        return False
    args = shlex.split(cmd)
    if not args:
        return False
    if args[0] == "git" and git_floor(args):
        return True
    if role == "verifier" and (starts_with(args, profile["test_commands"]) or plugin_script(args)):
        return True
    return starts_with(args, profile["agent_bash_allow"].get(role, []))


def main() -> None:
    event = json.load(sys.stdin)
    agent = event.get("agent_type")
    if agent not in READ_ONLY:
        return
    role = agent.split(":")[1]
    # -- fail closed: a hook that crashes lets the command run
    try:
        ok = allowed(role, event.get("tool_input", {}).get("command", ""), emily_profile.load())
    except (ValueError, KeyError, SystemExit):
        ok = False
    if ok:
        return
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": f"{agent} may run only its floor (read-only git"
        + (", the profile's test_commands, this plugin's scripts" if role == "verifier" else "")
        + ") and the profile's agent_bash_allow entries for its role, with no shell metacharacters",
    }}))


if __name__ == "__main__":
    main()
