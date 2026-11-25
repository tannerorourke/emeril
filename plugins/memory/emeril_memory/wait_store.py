"""Block until the memory store accepts a connection.

Used by: the emeril-memory systemd unit (ExecStartPre), or by hand
  python3 -m emeril_memory.wait_store <seconds>      (cwd: the memory plugin directory)
Retries db.connect() once a second. Exit 0 at the first success; exit 1 with one line when the seconds run out.
Imports no embedding model, so the wait costs no model load.
"""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import db  # noqa: E402


def wait(seconds, connect=None, sleep=time.sleep, clock=time.monotonic):
    """Return None once connect() succeeds, else the last error message when the seconds run out."""
    connect = connect or db.connect
    deadline = clock() + seconds
    while True:
        try:
            connect().close()
            return None
        except Exception as e:
            last = " ".join(str(e).split()) or type(e).__name__
        if clock() >= deadline:
            return last
        sleep(1)


def main(argv):
    if len(argv) != 2:
        sys.exit("usage: python3 -m emeril_memory.wait_store <seconds>")
    seconds = float(argv[1])
    # -- a connect that hangs must not outlast the wait
    os.environ.setdefault("PGCONNECT_TIMEOUT", "2")
    err = wait(seconds)
    if err is None:
        return 0
    print(f"wait_store: store not reachable after {argv[1]}s: {err}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
