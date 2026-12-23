"""Database migrations (Alembic). `garmin-mcp-migrate` brings a database up to date.

The server never changes the schema itself: on Railway this runs as the pre-deploy
step; when self-hosting, run it after every update.
"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from .db import Base

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
BASELINE = "0001"


def _config(connection=None) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    config.attributes["connection"] = connection
    return config


def head() -> str:
    return ScriptDirectory.from_config(_config()).get_current_head()


def current(engine: Engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def upgrade(engine: Engine) -> None:
    """Apply the migrations this database hasn't had yet, in order."""
    with engine.begin() as conn:
        config = _config(conn)
        if current_tables(conn) and MigrationContext.configure(conn).get_current_revision() is None:
            # Created before Alembic: bring it to the baseline the old way, then record that.
            _legacy_upgrade(conn)
            command.stamp(config, BASELINE)
        command.upgrade(config, "head")


def current_tables(conn) -> set[str]:
    return set(inspect(conn).get_table_names()) - {"alembic_version"}


def _legacy_upgrade(conn) -> None:
    """What the server used to do at startup: replace the old notes table, add new columns, create new tables."""
    tables = current_tables(conn)
    if "athlete_notes" in tables and "type" not in {c["name"] for c in inspect(conn).get_columns("athlete_notes")}:
        if conn.execute(text("SELECT COUNT(*) FROM athlete_notes")).scalar():
            raise RuntimeError("athlete_notes has rows in the old format; migrate them by hand.")
        conn.execute(text("DROP TABLE athlete_notes"))
        tables.discard("athlete_notes")
    for table in Base.metadata.sorted_tables:
        if table.name not in tables:
            continue
        have = {c["name"] for c in inspect(conn).get_columns(table.name)}
        for col in table.columns:
            if col.name not in have:
                if not col.nullable:
                    raise RuntimeError(f"Cannot auto-add NOT NULL column {table.name}.{col.name}")
                conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN "{col.name}" '
                                  f"{col.type.compile(dialect=conn.dialect)}"))
    Base.metadata.create_all(conn)


def main() -> None:
    from .config import load_settings
    from .db import make_engine

    settings = load_settings()
    engine = make_engine(settings.database_url)
    with engine.connect() as conn:
        was_empty = not current_tables(conn)
    before = current(engine)
    upgrade(engine)
    after = current(engine)
    if before == after:
        print("Database already up to date.")
    else:
        print(f"Database migrated: {before or ('empty' if was_empty else 'not versioned yet')} -> {after}.")
