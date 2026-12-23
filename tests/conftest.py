import os
import uuid

import pytest
import sqlalchemy
from sqlalchemy.orm import sessionmaker

from garmin_mcp.shared.db import User, init_db, make_engine
from garmin_mcp.shared.scoped import UserScopedDB

POSTGRES = os.getenv("GARMIN_MCP_TEST_POSTGRES_URL")  # e.g. postgresql+psycopg://test:test@127.0.0.1:55432/test
sqlite_only = pytest.mark.skipif(bool(POSTGRES), reason="about SQLite databases from before Postgres")


@pytest.fixture(autouse=True)
def on_postgres(monkeypatch):
    """With GARMIN_MCP_TEST_POSTGRES_URL set, every SQLite database a test opens becomes
    its own fresh Postgres database (same SQLite URL in one test = same database)."""
    if not POSTGRES:
        yield
        return
    import garmin_mcp.shared.db as db_module

    real = sqlalchemy.create_engine
    admin = real(POSTGRES, isolation_level="AUTOCOMMIT")
    mapped: dict[str, str] = {}
    engines = []

    def create_engine(url, *args, **kwargs):
        url = str(url)
        if url.startswith("sqlite"):
            if url not in mapped:
                name = f"t_{uuid.uuid4().hex[:12]}"
                with admin.connect() as conn:
                    conn.exec_driver_sql(f"CREATE DATABASE {name}")
                mapped[url] = POSTGRES.rsplit("/", 1)[0] + f"/{name}"
            url = mapped[url]
        engine = real(url, *args, **kwargs)
        engines.append(engine)
        return engine

    monkeypatch.setattr(db_module, "create_engine", create_engine)
    yield
    for engine in engines:
        engine.dispose()
    with admin.connect() as conn:
        for url in mapped.values():
            conn.exec_driver_sql(f"DROP DATABASE IF EXISTS {url.rsplit('/', 1)[1]} WITH (FORCE)")
    admin.dispose()


@pytest.fixture
def factory() -> sessionmaker:
    return init_db(make_engine("sqlite://"))


@pytest.fixture
def two_users(factory):
    orm = factory()
    a, b = User(name="alice"), User(name="bob")
    orm.add_all([a, b])
    orm.commit()
    return UserScopedDB(factory(), a.id), UserScopedDB(factory(), b.id)


def lap(i, step, kind, dist, dur, hr):
    """Synthetic Garmin lapDTO."""
    return {
        "lapIndex": i, "wktStepIndex": step, "intensityType": kind,
        "distance": dist, "duration": dur, "averageHR": hr, "maxHR": hr + 5,
        "averageRunCadence": 165.0, "lengthDTOs": [],
    }


def build_test_server(settings=None):
    """build_server() on a migrated database (the server itself never migrates)."""
    from garmin_mcp.server import build_server
    from garmin_mcp.shared.config import load_settings

    settings = settings or load_settings()
    init_db(make_engine(settings.database_url))
    return build_server(settings)
