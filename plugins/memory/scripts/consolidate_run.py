"""Launch the nightly consolidation run under its explicit profile.

Used by: cron
  python3 consolidate_run.py run [--prompt TEXT]   run /memory:consolidate (prompt override is for the load check)
  python3 consolidate_run.py check                 assert from system/init that only the memory plugin and service load
  python3 consolidate_run.py cron-line             print the nightly crontab line (03:30 local)
  python3 consolidate_run.py install-cron          add the line to the crontab, once the consolidate skill exists
The profile names the memory plugin and service on the command line and loads no user settings, so the
run has its own skill and tools and none of the user's harness. Stream log: <memory_dir>/logs/.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import emeril_profile as profile  # noqa: E402

PLUGIN = Path(__file__).resolve().parent.parent
SKILL = PLUGIN / "skills" / "consolidate" / "SKILL.md"
SERVER = "emeril-memory"
TOOLS = [f"mcp__{SERVER}__memory_{n}" for n in ("open", "recall", "peek", "write", "suppress", "close")]
ALLOWED = TOOLS + ["Read"]
CHECK_PROMPT = "Reply with the single word ok."
CRON_TIME = "30 3 * * *"


def command(prompt, mcp_config, strict=True):
    cmd = [shutil.which("claude"), "-p", prompt, "--setting-sources", "project,local",
           "--plugin-dir", str(PLUGIN), "--mcp-config", str(mcp_config)]
    if strict:
        cmd.append("--strict-mcp-config")
    cmd += ["--permission-mode", "dontAsk", "--allowedTools", *ALLOWED, "--tools", "Read",
            "--output-format", "stream-json", "--verbose"]
    return cmd


def run_profile(prompt, strict=True):
    """Run the profile in a fresh temp cwd; returns (stdout, stream log path)."""
    # -- TOOLKIT_HEADLESS silences the executor plugin's session hook, when that plugin is installed
    env = ({k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
           | {"EMERIL_HEADLESS": "1", "TOOLKIT_HEADLESS": "1"})
    logs = Path(profile.get("memory_dir")) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = logs / f"consolidate-{datetime.now():%Y%m%dT%H%M%S}.jsonl"
    with tempfile.TemporaryDirectory() as cwd:
        # -- the config is generated per run so the port is never hardcoded
        mcp = Path(cwd) / "mcp.json"
        url = f"http://127.0.0.1:{profile.get('memory_port')}/mcp"
        mcp.write_text(json.dumps({"mcpServers": {SERVER: {"type": "http", "url": url}}}))
        done = subprocess.run(command(prompt, mcp, strict), env=env, cwd=cwd, capture_output=True, text=True)
    log.write_text(done.stdout)
    return done, log


def events(stdout):
    return [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]


def check(strict=True):
    done, log = run_profile(CHECK_PROMPT, strict)
    init = next(e for e in events(done.stdout) if e.get("type") == "system" and e.get("subtype") == "init")
    # -- builtin plugins ship inside the CLI and cannot be unloaded; only loaded-from-disk plugins count
    plugins = sorted(p["name"] for p in init["plugins"] if p["path"] != "builtin")
    builtin = sorted(p["name"] for p in init["plugins"] if p["path"] == "builtin")
    servers = sorted(s["name"] for s in init["mcp_servers"])
    tools = sorted(init["tools"])
    print(f"plugins: {plugins}\nbuiltin_plugins: {builtin}\nmcp_servers: {servers}\ntools: {tools}\nlog: {log}")
    extra = [t for t in tools if t not in ALLOWED]
    ok = done.returncode == 0 and plugins == ["memory"] and servers == [SERVER] and not extra
    if not ok:
        print(f"FAIL: exit={done.returncode} extra_tools={extra}", file=sys.stderr)
    return 0 if ok else 1


def cron_line():
    return f"{CRON_TIME} {shutil.which('python3')} {Path(__file__).resolve()} run"


def install_cron():
    if not SKILL.is_file():
        sys.exit(f"refusing: {SKILL} does not exist; the consolidate skill is not built yet")
    current = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    line = cron_line()
    if line not in current.splitlines():
        subprocess.run(["crontab", "-"], input=current.rstrip("\n") + "\n" + line + "\n", text=True, check=True)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run").add_argument("--prompt", default="/memory:consolidate")
    for name in ("check", "cron-line", "install-cron"):
        sub.add_parser(name)
    args = ap.parse_args()
    if args.cmd == "run":
        done, log = run_profile(args.prompt)
        print(f"exit={done.returncode} log={log}")
        return done.returncode
    if args.cmd == "check":
        return check()
    if args.cmd == "cron-line":
        print(cron_line())
    else:
        install_cron()
    return 0


if __name__ == "__main__":
    sys.exit(main())
