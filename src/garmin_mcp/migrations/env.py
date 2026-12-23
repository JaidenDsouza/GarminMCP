"""Alembic environment. Run through shared/migrate.py, which passes the connection in."""

from alembic import context

from garmin_mcp.shared.db import Base

connection = context.config.attributes["connection"]
context.configure(
    connection=connection,
    target_metadata=Base.metadata,
    render_as_batch=connection.dialect.name == "sqlite",  # SQLite can't ALTER most things in place
)
with context.begin_transaction():
    context.run_migrations()
