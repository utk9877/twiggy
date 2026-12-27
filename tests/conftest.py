import os
import sys
import tempfile
from pathlib import Path

_DB = Path(tempfile.mkdtemp()) / "test.db"
os.environ["DATABASE_URL"] = os.getenv("TEST_DATABASE_URL", f"sqlite:///{_DB}")
os.environ["SIM_STAGE_SECONDS"] = "20"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

from app.seed import init_db  # noqa: E402

init_db()


@pytest.fixture
def make_user():
    from app.db import session_scope
    from app.geo import CITY_CENTERS
    from app.models import User
    import secrets

    def _make(diet="veg", allergens=(), city="Bengaluru", budget=None):
        with session_scope() as s:
            u = User(email=f"t-{secrets.token_hex(4)}@x.test", diet=diet, allergens=list(allergens), city=city,
                     address=f"Test St, {city}", lat=CITY_CENTERS[city][0], lng=CITY_CENTERS[city][1], budget=budget)
            s.add(u)
            s.flush()
            return u.id
    return _make


@pytest.fixture
def call():
    from app.mcp_server import run_tool
    return run_tool


@pytest.fixture(scope="session")
def client():
    """One app instance for all HTTP tests (the MCP session manager can only start once per process)."""
    from starlette.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        yield c
