# GarminMCP

GarminMCP is a [Model Context Protocol](https://modelcontextprotocol.io) server that
connects an AI assistant to your Garmin Connect account so it can coach your running.
It works with any MCP client: Claude, ChatGPT, Cursor, or anything else that speaks MCP.

A coach needs to see what you actually ran, know what you were supposed to run, and
remember what you told them last week. The server gives the assistant all three. It
syncs your runs from Garmin, keeps a training plan, sends structured workouts to your
watch, compares each run against its workout, and stores notes about your goals and
injuries between conversations.

A typical week looks like this:

- "How did this morning's intervals go?" The assistant syncs the run, checks each rep's
  pace and heart rate against the plan, and points out where you faded.
- "Plan next week. I've got a half marathon in six weeks and my left calf is tight."
  It saves the injury as a note, writes the week, and pushes the workouts to your watch.
- Next week it starts from that note and what you actually ran, not from scratch.

## Tools

**Runs**

| Tool | What it does |
|---|---|
| `sync_activities` | Pulls new runs from Garmin Connect, with laps, metrics and weather |
| `list_sessions` | One-line summaries of runs in a date range, newest first |
| `get_session` | One run in detail: each interval or lap, pace, heart rate, drift |
| `get_session_bins` | Heart rate and pace in 30-second slices inside each interval |
| `log_session_feedback` | Saves how a run felt (effort, notes) and the coach's assessment |

**Plans and workouts**

| Tool | What it does |
|---|---|
| `get_plan` | A week's plan (Monday to Sunday) and how each workout went |
| `save_plan` | Creates a week or updates its summary |
| `create_workout` | Adds a structured workout: warm-up, intervals, repeats, cool-down, pace or heart rate targets |
| `update_workout` | Changes a workout; if it's already on the watch, the change is sent to Garmin too |
| `delete_workout` | Removes a workout, also from Garmin |
| `push_workout` | Uploads a workout to Garmin and schedules it, so it syncs to the watch |
| `link_run` | Records which planned workout a run was, when that can't be worked out automatically |

**Notes about the athlete**

| Tool | What it does |
|---|---|
| `get_athlete_summary` | Current goal, injuries, constraints and preferences, plus recent weeks of training and how closely the plan was followed |
| `save_note` | Records something the athlete said (goal, injury, constraint, preference) |
| `list_notes` | History of notes, e.g. how an injury has changed over time |

Runs are matched to planned workouts automatically when the watch recorded the workout,
or when there's only one run that day. Each workout then shows as done, missed,
upcoming or waiting for a sync.

## How it works

- **Python, the official MCP SDK and SQLAlchemy.** The tools are thin wrappers; the
  logic lives in plain service functions that are tested directly.
- **Garmin access** goes through the unofficial
  [`garminconnect`](https://github.com/cyberjunky/python-garminconnect) library, since
  Garmin's official APIs are only open to business partners. Passwords are sent to
  Garmin once and never stored. The login tokens are encrypted (Fernet) with a key kept
  outside the database, and renewed tokens are saved under a per-user lock so two calls
  can't both use up the same refresh token.
- **Metrics are worked out at sync time.** Laps that belong to the same workout step are
  merged, so a 6 x 800 m session reads as six reps rather than a list of auto-laps.
  Heart rate is time-weighted, and heart rate drift (second half against first half) is
  worked out for each run.
- **Two ways to run it.** Locally over stdio with a SQLite file on your own machine, or
  hosted over HTTP for a few people with Postgres.
- **The hosted version is its own OAuth 2.1 server.** Clients register themselves, log
  in with PKCE, and get one-hour access tokens and 30-day refresh tokens that rotate on
  use. Tokens are stored as hashes. The login page is a Garmin login, so your identity
  is your Garmin account; new accounts need an invite code. An admin page lists users,
  changes the invite code and removes people along with all their data.
- **Every query is scoped to the calling user** through one wrapper class, so a user
  can't read another user's rows. The tests run everything with two users.
- **Dates follow the athlete's time zone** (from their Garmin profile), so an evening
  run lands on the right day even though the server runs in UTC.
- **Schema changes are Alembic migrations**, and a test fails if the models and the
  migrations ever disagree.
- **About 200 tests**, including the full OAuth flow over real HTTP. The whole suite can
  also run against Postgres.

## Running it

See [SELF_HOSTING.md](SELF_HOSTING.md) to run it on your own computer (one person,
stdio, SQLite).

## Limitations

- The Garmin library is unofficial, so Garmin can change or block it without notice.
- It's built for running. Other activity types aren't synced.

## Development

```sh
uv sync
uv run pytest
```

To run the same tests against Postgres:

```sh
docker run -d --rm -e POSTGRES_PASSWORD=test -e POSTGRES_USER=test -e POSTGRES_DB=test \
  -p 127.0.0.1:55432:5432 postgres:17
GARMIN_MCP_TEST_POSTGRES_URL=postgresql+psycopg://test:test@127.0.0.1:55432/test uv run pytest
```

To change a table, edit `src/garmin_mcp/shared/db.py`, then draft a migration and read
it before committing:

```sh
uv run garmin-mcp-migrate --new "Add a column for ..."
```
