# Running GarminMCP on your own computer

This is the simplest setup: your MCP client starts the server on your machine and talks
to it over stdio. Everything stays in a SQLite file on your computer.

You need Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).

## Install

```sh
git clone https://github.com/JaidenDsouza/GarminMCP.git
cd GarminMCP
uv sync
```

## 1. Make an encryption key

Your Garmin login tokens are stored encrypted. Run:

```sh
uv run garmin-mcp-login
```

With no key set, it prints a new one and stops. Save the key somewhere safe, such as a
password manager. Don't commit it. If you lose it, you just log in again.

## 2. Create the database

```sh
uv run garmin-mcp-migrate
```

The data goes in `~/.garmin_mcp/garmin_mcp.db`. Set `GARMIN_MCP_HOME` to use a
different folder.

## 3. Log in to Garmin

```sh
GARMIN_MCP_TOKEN_KEY=<your key> uv run garmin-mcp-login
```

Your password goes straight to Garmin and isn't stored. If your account uses two-factor
authentication, you'll be asked for the code.

## 4. Add it to your MCP client

The client needs to run `.venv/bin/garmin-mcp` from the project folder, with your key in
its environment. For Claude Desktop on macOS, edit
`~/Library/Application Support/Claude/claude_desktop_config.json`:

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

Other clients (Cursor, VS Code, and so on) take the same command and environment
variable in their own MCP settings. Restart the client and ask about your recent runs.

## Updating

After pulling new code, always run:

```sh
uv sync
uv run garmin-mcp-migrate
```

The server never changes the database structure on its own. If an update added a column
and you skip the migration, the server fails the first time it needs that column.

## Backups

Nothing is backed up automatically. To keep a copy, copy `~/.garmin_mcp/garmin_mcp.db`
while the server isn't running.

## Only run one copy

A Garmin login should be used from one place at a time. Each token renewal invalidates
the previous refresh token, so two servers sharing a login will eventually log each
other out. If you move to the hosted version, log in there fresh and remove the local
server from your client.
