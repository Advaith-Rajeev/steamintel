# SteamIntel

An LLM-powered database application that helps gamers and indie developers explore Steam's catalog. Instead of static search filters, users ask questions in plain English (for example, "Show me the top 5 highest-rated RPGs under $20"), and the agent writes and runs the SQL against a PostgreSQL database to answer them.

## Personas

- **Budget gamer:** finds highly rated games in a genre within a price limit.
- **Indie developer:** analyzes price trends, popular tags, and competition in a genre.

## Example questions

1. Show me the top 5 highest-rated RPGs under $20 that came out this year.
2. Which developers have published the most games with over 90% positive reviews?
3. What is the average price of an Indie game compared to an Action game?
4. Find games similar to Stardew Valley based on tags that are currently discounted.
5. List the top 10 most expensive games on Steam and their review scores.

## Team and file ownership

One owner per file so edits don't collide. If you need a change in someone else's file, message them.

| File | Owner | Purpose |
|---|---|---|
| `schema.sql` | TODO | ER-to-relational DDL (tables, keys, constraints) |
| `init.py`, `data_import_script.py`, `genre_aliases.json`, `load_reviews.py` | Team | Build the database from the Zenodo CSVs and clean names |
| `queries.sql` | AJ | Demo SQL queries (SELECT, INSERT, UPDATE, DELETE) |
| `tool.py`, `recommender.py`, `steam_local.py` | Alvin | LLM agent, its tools, recommendations, local Steam library |
| `api.py` | Alvin | Web API the frontend calls ([docs/API.md](docs/API.md)) |
| `updater.py`, `steam_api.py`, `schedule_updater.py`, `names.py` | Alvin | Keep data current from the Steam API, nightly |
| frontend | TODO | TypeScript UI that calls `api.py` |
| `README.md`, repo setup | TODO | Documentation and repo management |
| `report/`, [docs/PROPOSAL_CHANGES.md](docs/PROPOSAL_CHANGES.md) | All | Phase report, ER diagram, differences from the proposal |

## Tech stack

- **Database:** PostgreSQL (local)
- **Agent:** Python, Gemini API (`google-genai`, model `gemini-3.5-flash-lite`), `psycopg2`
- **Web API:** FastAPI + uvicorn (`api.py`)
- **Live data:** Steam Web API / store API (`steam_api.py`), refreshed nightly
- **Cache:** in memory in `tool.py`
- **Frontend:** TypeScript, in progress

## Dataset

Source: [steam-dataset-2025](https://github.com/vintagedon/steam-dataset-2025), CSV package from Zenodo ([record 17266923](https://zenodo.org/records/17266923), file `steam_dataset_2025_csv_package_v1.zip`, 320 MB). Unzip it to `data/steam_dataset_2025_csv/`. Data files are large, so do **not** commit them; `data/` is git-ignored.

The CSVs are a September 2025 snapshot. `updater.py` then adds what the CSVs lack: current USD prices, real review totals (the CSVs cap at 100 per game), Steam Deck status, Steam's user tags, and games released since.

## Setup

### 1. Prerequisites

- Python 3.10+
- PostgreSQL 14+ (from postgresql.org; remember the password you pick during install)
- A Gemini API key from Google AI Studio (free), unless you were given a `.env` with one
- A Steam Web API key (https://steamcommunity.com/dev/apikey) if users should be able to link their Steam account. Without it, chat still works; account linking doesn't.
- Chrome or Edge, to open SteamIntel in its own app window (any browser works in a tab)
- Node.js 22.12+ **only if you change the frontend**: the built app is already in `frontend/dist`

### 2. Install and configure

```bash
python init.py --setup-only
```

This creates `.venv`, installs `requirements.txt`, and runs a short **setup wizard**. It asks only for what `.env`
doesn't already have, tests each answer, and saves it:

- the Gemini key, and optionally the Steam key (each checked with a quick call);
- your PostgreSQL login (user, password, host, port). It then creates the `steamintel` database (UTF8) if it
  doesn't exist, and notes Postgres's data folder (`PGDATA`) so `start.py` can start the server for you.

**Given a filled-in `.env`?** Put it in the project folder first; the wizard then just confirms everything works.
`.env` is git-ignored: **never commit it**, it holds your keys. Run the wizard again any time with
`python init.py --setup-only`; to change an answer, delete that line from `.env` first.

### 3. Get the database

**Ready-made (recommended, about a minute):**

```bash
python init.py --restore
```

Downloads the finished database (about 50 MB) from the repo's latest GitHub release and loads it: 215,000+ games with current prices, real review totals, Steam Deck status, user tags, games released up to December 2026, and written review excerpts. `--restore path/to/steamintel_snapshot.dump` uses a file you already have.

**Or build it yourself from the dataset (30+ minutes):**

```bash
python init.py --data-dir data/steam_dataset_2025_csv
```

This loads the CSVs (if the database is empty), merges genre names into English and duplicate company names ("Valve" / "Valve Corporation"), and creates a **read-only database account** for the agent, adding `AGENT_DATABASE_URL` to `.env`. `--reload` rebuilds from scratch. Both ways create that account.

### 4. Bring it up to date from Steam (needs internet; ~30 min after building from the dataset, a few minutes after `--restore`)

```bash
python updater.py --batch-size 250
```

Fills in user tags, current prices, real review totals and Steam Deck status for every game, and (with `STEAM_API_KEY`) adds games released after September 2025. Safe to stop with Ctrl+C and re-run; finished batches are saved. `--dry-run` previews without saving.

Steam limits how fast it can be asked (about one request a second), so that's what sets the speed, not your PC. To stay under it: tags change slowly and are only re-fetched when over a week old (`--tag-days`), and if Steam answers "too many requests" (HTTP 429), the updater widens the gap between requests (up to 5 s) and eases back once Steam stops complaining.

**Keep it fresh automatically (Windows):**

```bash
python schedule_updater.py install --print   # preview the scheduled task
python schedule_updater.py install           # register it
python schedule_updater.py status            # last run, result, next run
python schedule_updater.py remove            # unregister it
```

The task starts at 3:00 AM, but only once the PC has been idle for 10 minutes. It stops if you come back and resumes the next time you're idle, runs at below-normal priority, skips when on battery, and catches up the next day if the PC was off. Each night it refreshes the 22,000 most out-of-date games (about 4 minutes), so the whole catalog is refreshed about once a week. Output goes to `logs/updater.log`.

### 5. Run it

```bash
python start.py
```

That's the whole app in one command: it starts PostgreSQL if it isn't running (set `PGDATA` in `.env` to its data
folder), starts the API, and opens SteamIntel at http://localhost:8000 in its own app window (Edge or Chrome,
no tabs or address bar). Ctrl+C stops it, and stops PostgreSQL again if `start.py` started it.

- `python start.py --browser` opens it in a normal browser tab; `--no-open` only runs the server; `--port 8001` picks another port.
- **Install it like an app:** in the window's `⋯` menu (Edge) or the install icon in the address bar (Chrome),
  choose **Install SteamIntel**. It then gets its own Start-menu and taskbar icon. It still needs `python start.py`
  running, since that's the server it talks to.
- API docs: http://localhost:8000/docs. Chat in the terminal instead: `python tool.py`.
- **Account linking** ("Connect Steam") needs `STEAM_API_KEY` in `.env`; without it the rest of the app works.

**Working on the frontend:** run the API with `uvicorn api:app --reload --port 8000` and, in a second terminal,
`cd frontend`, `npm ci`, `npm run dev`, then open http://localhost:5173 (it reloads as you edit). `start.py` rebuilds
`frontend/dist` on its own when Node is installed and the sources changed; commit the rebuilt `dist` with your change.

### Demo queries

```bash
psql -d steamintel -f queries.sql
```

## Database design

Entities: `game`, `developer`, `publisher`, `genre`, `tag`, `review`.

- Many-to-many relationships use junction tables: `game_developer`, `game_publisher`, `game_genre`, `game_tag`.
- `review` is one-to-one with `game`: `review.app_id` is a NOT NULL foreign key with a UNIQUE constraint.
- `tag` holds Steam's **user tags** ("Farming Sim", "Cozy", "Roguelike"); `game_tag` links each game to its top 20.
- `game_refresh` is bookkeeping for the updater (when each game was last refreshed, and whether it's still on the store), not part of the ER design.

The ER diagram is in `report/`. How the built project differs from the proposal: [docs/PROPOSAL_CHANGES.md](docs/PROPOSAL_CHANGES.md).

## Agent tools (`tool.py`)

| Tool | What it does |
|---|---|
| `get_database_schema()` | Returns tables and columns so the LLM writes valid SQL |
| `execute_sql(sql_query)` | Runs a read-only SELECT and returns up to 50 rows |
| `fetch_cache(key)` | Looks up a cached result |
| `get_metadata(game_ID)` | Price, reviews, Deck status, genres, tags, developers and publishers for one game |
| `get_userLib()` | The user's Steam games and playtime (Steam Web API, or the local Steam files) |
| `get_user_profile()` | The user's taste profile: genres/tags they play most (weighted 0-1), cached |
| `find_reccomendations(limit, max_price_usd, min_reviews)` | Unowned games ranked by profile match × review score × review count |
| `find_similar_games(game_name, ...)` | Games sharing the most user tags with a named game; works without a linked account |
| `get_reviews(game_name, sentiment, limit)` | The game's overall score plus written review excerpts (most helpful, from a 2025 sample), for "what do players say about X?" |

In the web app, the library tools use the Steam account the user linked, and nothing if they haven't; each user only ever sees their own. The terminal chat uses `STEAM_ID` from `.env`.

The agent connects with a read-only database account, so Postgres itself refuses any write the model might attempt.

## Status

- [x] Proposal
- [x] ER diagram (differences from the built schema: [docs/PROPOSAL_CHANGES.md](docs/PROPOSAL_CHANGES.md))
- [x] `schema.sql`, `init.py`, data import
- [x] `queries.sql`
- [x] Agent tools (`tool.py`), tested end to end with Gemini
- [x] Live data: updater, nightly schedule, user tags, new releases
- [x] Web API (`api.py`)
- [ ] Frontend
- [ ] Phase report
- [ ] Demo
