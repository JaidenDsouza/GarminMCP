# GarminMCP

An [MCP](https://modelcontextprotocol.io) server that lets Claude act as a running
coach using your Garmin Connect data. Claude can sync your runs, look at laps, heart
rate and pace in 30-second slices, plan training weeks, push structured workouts to
your watch, compare what you planned with what you ran, and keep notes about you
between conversations.

It runs two ways:

- **On your own computer** (stdio): Claude Desktop starts it; your data stays in a
  SQLite file on your machine.
- **Hosted** (HTTP + OAuth): one server for a few invited people, added in Claude as a
  connector. Each person logs in with their Garmin account.

## How it works

- 15 MCP tools over a SQLAlchemy database (SQLite locally, Postgres when hosted).
  Every query goes through a per-user wrapper, so one user can't read another's rows.
- Garmin access uses the unofficial [`garminconnect`](https://github.com/cyberjunky/python-garminconnect)
  library. Your password is sent to Garmin once and never stored; the login tokens are
  stored encrypted (Fernet) with a key kept outside the database.
- Hosted mode is its own OAuth 2.1 authorization server (PKCE, dynamic client
  registration, 1-hour access tokens, rotating 30-day refresh tokens, stored hashed).
  The login page is a Garmin login; new accounts also need an invite code.
- Schema changes are Alembic migrations.

## Run it on your own computer (Claude Desktop)

Needs Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/JaidenDsouza/GarminMCP.git
cd GarminMCP
uv sync
```

1. **Make an encryption key.** Run `uv run garmin-mcp-login`. With no key set it prints
   a new one. Keep it somewhere safe (a password manager); don't commit it.
2. **Create the database:**
   ```sh
   uv run garmin-mcp-migrate
   ```
3. **Log in to Garmin** (your password goes to Garmin only; MFA is supported):
   ```sh
   GARMIN_MCP_TOKEN_KEY=<your key> uv run garmin-mcp-login
   ```
4. **Add it to Claude Desktop.** In `~/Library/Application Support/Claude/claude_desktop_config.json`
   (macOS):
   ```json
   {
     "mcpServers": {
       "garmin": {
         "command": "/full/path/to/GarminMCP/.venv/bin/garmin-mcp",
         "env": { "GARMIN_MCP_TOKEN_KEY": "<your key>" }
       }
     }
   }
   ```
   Restart Claude Desktop and ask it about your recent runs.

**After every update** (`git pull`), run:

```sh
uv sync
uv run garmin-mcp-migrate
```

The server never changes the database structure by itself. If you skip this after an
update that added a column, the server fails when it first uses that column.

Your data lives in `~/.garmin_mcp/garmin_mcp.db` (change the folder with
`GARMIN_MCP_HOME`). There are no automatic backups: copy that file if you want one.

## Host it (several people, Claude connector)

Built for Railway, but any host that runs a Python web service with Postgres works.

| Variable | Value |
|---|---|
| `GARMIN_MCP_TRANSPORT` | `http` |
| `GARMIN_MCP_HOST` | `::` (IPv6 and IPv4; Railway's health check uses IPv6) |
| `GARMIN_MCP_PUBLIC_URL` | the public https address, e.g. `https://garmin.example.com` |
| `GARMIN_MCP_TOKEN_KEY` | a new key, only on the server |
| `GARMIN_MCP_ADMIN_PROFILE_ID` | your Garmin profile id (gives you `/admin`) |
| `GARMIN_MCP_INVITE_CODE` | the first invite code (change it later on `/admin`) |
| `GARMIN_MCP_TRUST_PROXY` | `true` behind Railway's proxy (rate limits use `X-Real-IP`) |
| `DATABASE_URL` | set by Railway's Postgres (or use `GARMIN_MCP_DB_URL`) |
| `PORT` | set by Railway |

- **Pre-deploy command:** `python -m garmin_mcp.shared.migrate` (runs before each
  deploy; a failed migration stops the deploy and the old version keeps running).
- **Start command:** `python -m garmin_mcp`
- **Health check:** `/health`
- **One replica.** The per-user Garmin lock and the login rate limit live in memory.

Then in Claude: Settings → Connectors → add a custom connector with the URL
`<public url>/mcp`, and log in on the page that opens. Manage people and the invite
code at `<public url>/admin`.

**Moving a local database to the hosted one** (once, while Claude Desktop is quit):

```sh
uv run garmin-mcp-migrate                    # local database up to date
uv run garmin-mcp-copy-db --target "<DATABASE_PUBLIC_URL>" --rename "Your Name"
```

Garmin logins are not copied: log in again on the hosted server, so each login has
one owner. Turn the database's public access off again afterwards.

**Known risk:** no backups are configured. Garmin data can be synced again, but
notes, plans and the links between runs and workouts would be lost with the database.

## Development

```sh
uv run pytest                                   # SQLite
docker run -d --rm -e POSTGRES_PASSWORD=test -e POSTGRES_USER=test -e POSTGRES_DB=test \
  -p 127.0.0.1:55432:5432 postgres:17
GARMIN_MCP_TEST_POSTGRES_URL=postgresql+psycopg://test:test@127.0.0.1:55432/test uv run pytest
```

With `GARMIN_MCP_TEST_POSTGRES_URL` set, every test database becomes its own Postgres
database.

**Changing a table:** edit `src/garmin_mcp/shared/db.py`, then draft the migration and
review it before committing:

```sh
uv run garmin-mcp-migrate --new "Add a column for ..."
```

A test fails if `db.py` and the migrations ever disagree.
