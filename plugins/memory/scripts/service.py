"""Control the memory service's systemd user unit.

  python3 service.py install   render the unit with this plugin and this python, install, enable
  python3 service.py start|stop|status
Unit: ~/.config/systemd/user/emeril-memory.service. Logs: journalctl --user -u emeril-memory
"""
import subprocess
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
TEMPLATE = PLUGIN / "systemd" / "emeril-memory.service"
UNIT = "emeril-memory"
TARGET = Path.home() / ".config" / "systemd" / "user" / f"{UNIT}.service"


def home_rel(p: Path) -> str:
    return f"%h/{p.relative_to(Path.home())}" if p.is_relative_to(Path.home()) else str(p)


def systemctl(*args):
    subprocess.run(["systemctl", "--user", *args], check=args[0] != "status")


def install():
    text = TEMPLATE.read_text().replace("@PLUGIN@", home_rel(PLUGIN)).replace("@PYTHON@", home_rel(Path(sys.executable)))
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(text)
    systemctl("daemon-reload")
    systemctl("enable", UNIT)
    print(f"installed {TARGET}")


COMMANDS = {
    "install": install,
    "start": lambda: systemctl("start", UNIT),
    "stop": lambda: systemctl("stop", UNIT),
    "status": lambda: systemctl("status", "--no-pager", UNIT),
}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        sys.exit(f"usage: service.py {{{'|'.join(COMMANDS)}}}")
    COMMANDS[sys.argv[1]]()
