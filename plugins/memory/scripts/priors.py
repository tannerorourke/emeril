"""Refresh the stored recall inputs: priors, record embeddings, the lexicon.

Used by: hand, nightly consolidation, and cron until consolidation runs it
  python3 priors.py [refresh]   recompute and print the counts
  python3 priors.py cron-line   print a nightly crontab line (not installed)
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from emeril_memory import priors  # noqa: E402
from emeril_memory.store import Store  # noqa: E402


def refresh():
    store = Store()
    out = priors.refresh(store.conn(), store.embed_passages)
    print(" ".join(f"{k}={v}" for k, v in out.items()))


def cron_line():
    print(f"15 3 * * * {sys.executable} {Path(__file__).resolve()} refresh")


COMMANDS = {"refresh": refresh, "cron-line": cron_line}

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "refresh"
    if cmd not in COMMANDS or len(sys.argv) > 2:
        sys.exit(f"usage: priors.py [{'|'.join(COMMANDS)}]")
    COMMANDS[cmd]()
