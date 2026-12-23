from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Column, Integer, MetaData, String, Table, inspect, text

from conftest import build_test_server
from garmin_mcp.server import build_server
from garmin_mcp.shared import migrate
from garmin_mcp.shared.db import Base, make_engine


def schema_drift(engine) -> list:
    with engine.connect() as conn:
        return compare_metadata(MigrationContext.configure(conn), Base.metadata)


def test_fresh_database_is_migrated_to_head(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'new.db'}")
    migrate.upgrade(engine)
    assert migrate.current(engine) == migrate.head()
    assert set(Base.metadata.tables) <= set(inspect(engine).get_table_names())


def test_migrations_match_the_models(tmp_path):
    """Fails if a table or column was changed in db.py without a migration."""
    engine = make_engine(f"sqlite:///{tmp_path / 'new.db'}")
    migrate.upgrade(engine)
    assert schema_drift(engine) == []


def test_running_it_again_changes_nothing(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'new.db'}")
    migrate.upgrade(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users (name, created_at) VALUES ('sam', '2026-12-01')"))
    migrate.upgrade(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT name FROM users")).scalars().all() == ["sam"]


def test_database_from_before_alembic_is_brought_up_and_keeps_its_data(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'old.db'}")
    old = MetaData()  # a Phase 1 users table: no is_admin / time_zone yet, no alembic_version
    Table("users", old, Column("id", Integer, primary_key=True), Column("name", String(200)),
          Column("created_at", String))
    old.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users (name, created_at) VALUES ('local', '2026-11-01')"))

    migrate.upgrade(engine)
    assert migrate.current(engine) == migrate.head()
    columns = {c["name"] for c in inspect(engine).get_columns("users")}
    assert {"is_admin", "time_zone"} <= columns
    with engine.connect() as conn:
        assert conn.execute(text("SELECT name FROM users")).scalars().all() == ["local"]


def test_the_server_never_changes_the_schema(tmp_path, monkeypatch):
    monkeypatch.setenv("GARMIN_MCP_HOME", str(tmp_path))
    build_server()
    engine = make_engine(f"sqlite:///{tmp_path / 'garmin_mcp.db'}")
    assert inspect(engine).get_table_names() == []


def test_migrate_command(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GARMIN_MCP_HOME", str(tmp_path / "not-created-yet"))
    monkeypatch.setattr("sys.argv", ["garmin-mcp-migrate"])
    migrate.main()
    assert "migrated: empty -> " in capsys.readouterr().out
    migrate.main()
    assert "already up to date" in capsys.readouterr().out
    build_test_server()  # and the server opens it
