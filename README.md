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
| `insert_data.sql` | AJ | INSERT statements that fill the database |
| `queries.sql` | AJ | Demo SQL queries (SELECT, INSERT, UPDATE, DELETE) |
| `tool.py` | Alvin | LLM agent and its tools |
| `updater.py`, `steam_api.py`, `schedule_updater.py` | Alvin | Refresh prices, reviews and Steam Deck status from the Steam API, nightly |
| `README.md`, repo setup | TODO | Documentation and repo management |
| `report/` | All | Phase report and ER diagram |

## Tech stack

- **Database:** PostgreSQL (local)
- **Agent:** Python, Gemini API (`google-genai`), `psycopg2`
- **Cache:** in-memory in `tool.py` for now (Redis is a possible later upgrade)
- **Frontend:** planned, not started

## Dataset

Source: [steam-dataset-2025](https://github.com/vintagedon/steam-dataset-2025).

- The GitHub repo only contains a 5,000-game sample in its `raw` folder, which is enough for development.
- The full dataset (about 240k applications) is on Zenodo, DOI `10.5281/zenodo.17266922`. The CSV release is about 85 MB.
- Data files are large, so do **not** commit them. Keep them in a local `data/` folder (ignored by Git).

## Setup

### 1. Prerequisites

- Python 3.10+
- PostgreSQL 14+ (or Docker)
- A Gemini API key from Google AI Studio
- Optional: a Steam Web API key and your SteamID64 (for the library and recommendation tools)

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

`requirements.txt` should contain:

```
google-genai
psycopg2-binary
python-dotenv
requests
```

### 3. Environment variables

Copy `.env.example` to `.env` and fill in your values. **Never commit `.env`.**

```
GEMINI_API_KEY=
DATABASE_URL=postgresql://postgres@localhost:5432/steamintel
STEAM_API_KEY=
STEAM_ID=
GEMINI_MODEL=gemini-3.5-flash-lite
```

### 4. Build the database

```bash
createdb steamintel
psql -d steamintel -f schema.sql
psql -d steamintel -f insert_data.sql
```

Check that it worked:

```bash
psql -d steamintel -c "\dt"
psql -d steamintel -c "SELECT COUNT(*) FROM game;"
```

To start over from scratch:

```bash
dropdb steamintel && createdb steamintel
```

### 5. Refresh from Steam (optional, needs internet)

The CSVs are a September 2025 snapshot: about 28% of games have no USD price, review totals stop at 100 per game, and every game's Steam Deck status is `Unknown`. `updater.py` fetches current values from Steam's store API in batches of 100 games:

```bash
python updater.py --dry-run      # preview the first batch, saves nothing
python updater.py                # every game not refreshed in 7 days (~25 min for all 150k)
python updater.py --limit 1000   # a smaller run
```

It's safe to stop with Ctrl+C and re-run: finished batches are saved, and recently refreshed games are skipped. Refresh times are stored in `game_refresh`. Rebuilding the database clears them, so run the updater again afterwards. No Steam API key is needed. For the first full run, `--batch-size 250` cuts it to about 10 minutes.

**Keep it fresh automatically (Windows):**

```bash
python schedule_updater.py install --print   # preview the scheduled task
python schedule_updater.py install           # register it
python schedule_updater.py status            # last run, result, next run
python schedule_updater.py remove            # unregister it
```

The task starts at 3:00 AM, but only once the PC has been idle for 10 minutes. It stops if you come back and resumes the next time you're idle, runs at below-normal priority, skips when on battery, and catches up the next day if the PC was off. Each night it refreshes the 22,000 most out-of-date games (about 4 minutes), so the whole catalog is refreshed about once a week. Set `PGDATA` in `.env` to your Postgres data folder and it will also start the database for the run and stop it afterwards. Output goes to `logs/updater.log`.

### 6. Run the agent

```bash
python tool.py
```

Then type a question at the `>` prompt. Type `quit` to exit.

## Database design

Entities: `game`, `developer`, `publisher`, `genre`, `tag`, `review`.

- Many-to-many relationships use junction tables: `game_developer`, `game_publisher`, `game_genre`, `game_tag`.
- `review` is one-to-one with `game`: `review.app_id` is a NOT NULL foreign key with a UNIQUE constraint.

The ER diagram is in `report/`.

## Agent tools (`tool.py`)

| Tool | What it does |
|---|---|
| `get_database_schema()` | Returns tables and columns so the LLM writes valid SQL |
| `execute_sql(sql_query)` | Runs a read-only SELECT and returns up to 50 rows |
| `fetch_cache(key)` | Looks up a cached result |
| `get_metadata(game_ID)` | Name, price, genres, developers, and review score for one game |
| `get_userLib()` | Pulls the user's owned games from the Steam API |
| `get_user_profile()` | The user's taste profile: genres/tags they play most (weighted 0-1), built by `recommender.py` and cached |
| `find_reccomendations(limit, max_price_usd, min_reviews)` | Unowned games ranked by profile match × review score × review count, with the genres/tags that matched |

The agent's database connection is read-only, so it can't modify data.

## Status

- [x] Proposal
- [x] ER diagram (needs rename and Tag cleanup)
- [x] Agent tools (`tool.py`)
- [ ] `schema.sql`
- [ ] `insert_data.sql`
- [ ] `queries.sql`
- [ ] Phase report
- [ ] Demo
- [ ] Frontend

## Open decisions

- `tool.py` currently queries the dataset's raw tables (`applications`, `reviews`, and so on). It needs to be pointed at our own schema (`game`, `review`, and so on) so the report, database, and app agree.
- `find_reccomendations` depends on `description_embedding`, which only exists in the full Postgres dump. Decide whether to keep it or recommend by shared genres and tags instead.
