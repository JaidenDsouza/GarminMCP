"""Copy a local SQLite database into a new (hosted) database, once.

    garmin-mcp-copy-db --target "$DATABASE_PUBLIC_URL" [--source sqlite:///...] [--rename "Your Name"]

Both databases must be migrated to the same version first (garmin-mcp-migrate).
Copies every table in foreign-key order with ids kept, so links still match.
Leaves out what belongs to this machine: Garmin tokens (the hosted server gets its
own login, so one login keeps one owner), OAuth and admin sessions, and the invite
code (the hosted server sets its own).
"""

import argparse
from datetime import timezone

from sqlalchemy import DateTime, Integer, func, insert, select, text
from sqlalchemy.engine import Engine

from .db import Base, GarminAccount, User, make_engine
from .migrate import current, head

NOT_COPIED = {"oauth_clients", "oauth_requests", "oauth_codes", "auth_tokens", "admin_sessions", "app_settings"}


class CopyError(Exception):
    pass


def normalize_url(url: str) -> str:
    """Railway gives postgresql://...; SQLAlchemy needs the driver named."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def _rows(conn, table, rename_local: str | None) -> list[dict]:
    tz_columns = [c.name for c in table.columns if isinstance(c.type, DateTime) and c.type.timezone]
    rows = []
    for row in conn.execute(select(table)):
        row = dict(row._mapping)
        for name in tz_columns:  # SQLite drops tzinfo; the values were written in UTC
            if row[name] is not None and row[name].tzinfo is None:
                row[name] = row[name].replace(tzinfo=timezone.utc)
        if table.name == GarminAccount.__tablename__:
            row.update(tokens_encrypted=None, status="needs_login",
                       last_error="Moved to the hosted server; log in there.")
        if table.name == User.__tablename__ and rename_local and row["name"] == "local":
            row["name"] = rename_local
        rows.append(row)
    return rows


def copy(source: Engine, target: Engine, rename_local: str | None = None) -> dict[str, int]:
    """Returns rows copied per table. Refuses a target that isn't migrated or isn't empty."""
    for label, engine in (("source", source), ("target", target)):
        if current(engine) != head():
            raise CopyError(f"The {label} database isn't up to date: run garmin-mcp-migrate on it first.")
    with target.connect() as conn:
        if conn.execute(select(func.count()).select_from(User)).scalar():
            raise CopyError("The target database already has users; refusing to copy into it.")

    tables = [t for t in Base.metadata.sorted_tables if t.name not in NOT_COPIED]
    copied = {}
    with source.connect() as src, target.begin() as dst:
        for table in tables:
            rows = _rows(src, table, rename_local)
            if rows:
                dst.execute(insert(table), rows)
            copied[table.name] = len(rows)
        if target.dialect.name == "postgresql":
            # Ids were inserted directly, so move each id counter past the highest one.
            for table in tables:
                pk = list(table.primary_key.columns)
                if len(pk) == 1 and isinstance(pk[0].type, Integer) and pk[0].autoincrement is not False:
                    dst.execute(text(
                        f"SELECT setval(pg_get_serial_sequence('{table.name}', '{pk[0].name}'), "
                        f"COALESCE(MAX({pk[0].name}), 1), MAX({pk[0].name}) IS NOT NULL) FROM {table.name}"))
        for table in tables:
            have = dst.execute(select(func.count()).select_from(table)).scalar()
            if have != copied[table.name]:
                raise CopyError(f"{table.name}: copied {copied[table.name]} rows but the target has {have}.")
    return copied


def main() -> None:
    from .config import load_settings

    parser = argparse.ArgumentParser(description="Copy the local database into a new hosted database, once.")
    parser.add_argument("--target", required=True, help="target database URL, e.g. Railway's DATABASE_PUBLIC_URL")
    parser.add_argument("--source", help="source database URL (default: this machine's database)")
    parser.add_argument("--rename", help='new name for the user called "local"')
    args = parser.parse_args()
    source = make_engine(normalize_url(args.source or load_settings().database_url))
    target = make_engine(normalize_url(args.target))
    try:
        copied = copy(source, target, args.rename)
    except CopyError as e:
        raise SystemExit(f"Not copied: {e}")
    for name, n in copied.items():
        print(f"{name:20} {n}")
    print("Copied. Garmin logins were not copied: log in on the hosted server.")
