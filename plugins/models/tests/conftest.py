# Purpose: pytest path setup and the synthetic world fixture used by every test.
# Commands: python3 -m pytest -q plugins/models/tests
import os
import sys
import uuid
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
sys.path.insert(0, str(PLUGIN / "tests"))


@pytest.fixture(scope="session")
def world(tmp_path_factory):
    """A temporary schema in the memory database holding fixture rows only; dropped at the end."""
    import fixture
    from emily_models.memory import open_store
    schema = f"models_test_{uuid.uuid4().hex[:8]}"
    os.environ["PGOPTIONS"] = f"-c search_path={schema},public"
    store = open_store()
    conn = store.conn()
    conn.execute(f"CREATE SCHEMA {schema}")
    for sql in sorted((PLUGIN.parent / "memory" / "migrations").glob("*.sql")):
        conn.execute(sql.read_text())
    w = fixture.populate(conn, tmp_path_factory.mktemp("world"))
    w["store"] = store
    yield w
    conn.execute(f"DROP SCHEMA {schema} CASCADE")
    del os.environ["PGOPTIONS"]
