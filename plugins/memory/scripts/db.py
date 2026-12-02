"""Memory store control: start Postgres, apply migrations, reset, stop.

Used by: hand and the memory service
  python3 db.py up       start the container (creates pg.env on first run)
  python3 db.py migrate  apply unapplied migrations/*.sql in order
  python3 db.py reset    drop everything in schema public (dev only)
  python3 db.py down     stop the container, keep the data volume
  python3 db.py dsn      print the connection string without the password
Credentials live in <memory_dir>/pg.env (mode 600).
Env EMERIL_PG_DSN names another database for every command and for the service, such as a scratch copy.
"""
import os
import secrets
import subprocess
import sys
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
import emeril_profile as profile  # noqa: E402

PLUGIN = Path(__file__).resolve().parent.parent
COMPOSE = PLUGIN / "compose.yaml"
MIGRATIONS = PLUGIN / "migrations"
DSN = os.environ.get("EMERIL_PG_DSN", "postgresql://emeril@127.0.0.1:5433/emeril")


def env_file() -> Path:
    return Path(profile.get("memory_dir")) / "pg.env"


def password() -> str:
    key, _, value = env_file().read_text().strip().partition("=")
    assert key == "EMERIL_PG_PASSWORD"
    return value


def connect():
    return psycopg.connect(DSN, password=password())


def compose(*args):
    subprocess.run(
        ["docker", "compose", "--env-file", str(env_file()), "-f", str(COMPOSE), *args],
        check=True,
    )


def up():
    path = env_file()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600)
        path.write_text(f"EMERIL_PG_PASSWORD={secrets.token_urlsafe(24)}\n")
    compose("up", "-d", "--wait")


def migrate():
    with connect() as conn:
        # -- first run: the ledger does not exist yet
        (exists,) = conn.execute("SELECT to_regclass('public.schema_migrations') IS NOT NULL").fetchone()
        applied = set()
        if exists:
            applied = {r[0] for r in conn.execute("SELECT name FROM schema_migrations")}
        conn.commit()
        for sql in sorted(MIGRATIONS.glob("*.sql")):
            if sql.name in applied:
                continue
            with conn.transaction():
                conn.execute(sql.read_text())
                conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (sql.name,))
            print(f"applied {sql.name}")


def reset():
    with connect() as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
        conn.commit()
    print("reset")


COMMANDS = {
    "up": up,
    "migrate": migrate,
    "reset": reset,
    "down": lambda: compose("down"),
    "dsn": lambda: print(DSN),
}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        sys.exit(f"usage: db.py {{{'|'.join(COMMANDS)}}}")
    COMMANDS[sys.argv[1]]()
