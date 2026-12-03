"""Set up dependencies, load the midterm database, normalize genre and company names,
and create the agent's read-only database account."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import urlsplit, urlunsplit, quote
import venv

ROOT = Path(__file__).resolve().parent
TABLES = ("game", "developer", "publisher", "genre", "tag", "review",
          "game_developer", "game_publisher", "game_genre", "game_tag")
AGENT_ROLE = "steamintel_agent"
# The ready-made database: a pg_dump attached to the repo's GitHub release. "latest/download" always
# points at the newest release's file, so shipping a newer snapshot never needs a code change.
SNAPSHOT_URL = "https://github.com/Advaith-Rajeev/steamintel/releases/latest/download/steamintel_snapshot.dump"


def normalize_companies(conn):
    """Merge developer/publisher rows that are the same company under different spellings
    ("Valve" / "Valve Corporation", "CAPCOM Co., Ltd." / "Capcom"). Returns rows merged per table.

    The name kept is the one linked to the most games. Without this, "which developer made
    the most ..." splits one company's games across several rows.
    """
    import psycopg2.extras
    from names import company_key

    merged = {}
    with conn:
        with conn.cursor() as cur:
            for table, id_col, link in (("developer", "developer_id", "game_developer"),
                                        ("publisher", "publisher_id", "game_publisher")):
                cur.execute(f"""
                    SELECT t.{id_col}, t.name, COUNT(l.app_id)
                    FROM {table} t LEFT JOIN {link} l ON l.{id_col} = t.{id_col}
                    GROUP BY t.{id_col}, t.name
                """)
                groups = {}
                for id_, name, games in cur.fetchall():
                    groups.setdefault(company_key(name), []).append((-games, len(name), id_))
                mapping = []
                for rows in groups.values():
                    if len(rows) > 1:
                        rows.sort()  # most games first, then the shortest name, then the oldest ID
                        keep = rows[0][2]
                        mapping += [(old, keep) for _, _, old in rows[1:]]
                merged[table] = len(mapping)
                if not mapping:
                    continue
                cur.execute("CREATE TEMP TABLE merge_map (old_id INTEGER, keep_id INTEGER) ON COMMIT DROP")
                psycopg2.extras.execute_values(cur, "INSERT INTO merge_map VALUES %s", mapping)
                cur.execute(f"""INSERT INTO {link} (app_id, {id_col})
                                SELECT l.app_id, m.keep_id FROM {link} l JOIN merge_map m ON l.{id_col} = m.old_id
                                ON CONFLICT DO NOTHING""")
                cur.execute(f"DELETE FROM {link} l USING merge_map m WHERE l.{id_col} = m.old_id")
                cur.execute(f"DELETE FROM {table} t USING merge_map m WHERE t.{id_col} = m.old_id")
                cur.execute("DROP TABLE merge_map")
    return merged


def setup_agent_role(conn, url):
    """Create a database account that can only read, for tool.py's Gemini agent. Returns its URL.

    tool.py already opens its connection read-only, but that's enforced by our code. With this
    account, Postgres itself refuses any INSERT/UPDATE/DELETE/DROP the model might write.
    """
    password = os.getenv("AGENT_DB_PASSWORD")
    with conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (AGENT_ROLE,))
            if cur.fetchone() is None:
                cur.execute(f"CREATE ROLE {AGENT_ROLE} LOGIN")
            if password:
                cur.execute(f"ALTER ROLE {AGENT_ROLE} PASSWORD %s", (password,))
            cur.execute("SELECT current_database()")
            db = cur.fetchone()[0]
            cur.execute(f'GRANT CONNECT ON DATABASE "{db}" TO {AGENT_ROLE}')
            cur.execute(f"GRANT USAGE ON SCHEMA public TO {AGENT_ROLE}")
            cur.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {AGENT_ROLE}")
            # tables created later (e.g. game_refresh by updater.py) are readable too
            cur.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO {AGENT_ROLE}")
            cur.execute(f"ALTER ROLE {AGENT_ROLE} SET default_transaction_read_only = on")
    parts = urlsplit(url)
    userinfo = AGENT_ROLE + (":" + quote(password, safe="") if password else "")
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit(parts._replace(netloc=f"{userinfo}@{host}"))


def _pg_tool(name):
    # pg_restore may not be on PATH on Windows; the installer puts it in Program Files\PostgreSQL\<ver>\bin
    found = shutil.which(name)
    if found:
        return found
    for bin_dir in sorted(Path(r"C:\Program Files\PostgreSQL").glob("*/bin"), reverse=True):
        if (bin_dir / f"{name}.exe").exists():
            return str(bin_dir / f"{name}.exe")
    raise FileNotFoundError(f"{name} not found. Add PostgreSQL's bin folder to PATH.")


def restore_snapshot(source, url):
    """Load the ready-made database (a pg_dump file) instead of importing the CSVs and running
    the updater: about a minute instead of 30+. source is a file path or an http(s) URL.

    Replaces any SteamIntel tables already in the database, in one transaction: if anything
    fails, the database is left exactly as it was.
    """
    path = Path(source)
    if str(source).startswith(("http://", "https://")):
        import requests
        path = ROOT / "data" / "steamintel_snapshot.dump"
        path.parent.mkdir(exist_ok=True)
        print(f"Downloading the database snapshot from {source} ...", flush=True)
        with requests.get(source, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            with path.open("wb") as f:
                for chunk in resp.iter_content(1 << 20):
                    f.write(chunk)
    if not path.is_file():
        raise ValueError(f"Snapshot not found: {path}")
    print(f"Restoring {path.name} ({path.stat().st_size / 1e6:.1f} MB) ...", flush=True)
    subprocess.run([_pg_tool("pg_restore"), "--clean", "--if-exists", "--no-owner", "--no-privileges",
                    "--single-transaction", "--exit-on-error", "-d", url, str(path)], check=True)


def _save_env(key, value):
    # add a setting to .env if it isn't there yet (never overwrites what the user set)
    env = ROOT / ".env"
    text = env.read_text(encoding="utf-8") if env.exists() else ""
    if any(line.split("=", 1)[0].strip() == key for line in text.splitlines()):
        return False
    env.write_text(text + ("" if text.endswith("\n") or not text else "\n") + f"{key}={value}\n", encoding="utf-8")
    return True


def _set_env(key, value):
    # set a setting in .env, replacing its line if there is one (the wizard's answers)
    env = ROOT / ".env"
    lines = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
    for i, line in enumerate(lines):
        if line.split("=", 1)[0].strip() == key:
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    env.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.environ[key] = value


def _ask(question, default=""):
    answer = input(f"  {question}" + (f" [{default}]" if default else "") + ": ").strip()
    return answer or default


def _ask_secret(question):
    import getpass
    return getpass.getpass(f"  {question} (typing is hidden; paste and press Enter): ").strip()


def _check_gemini_key(key):
    try:
        from google import genai
        client = genai.Client(api_key=key)  # keep a reference: the listing needs the client still open
        next(iter(client.models.list(config={"page_size": 1})))
        return None
    except Exception as exc:
        return str(exc).splitlines()[0][:160]


def _check_steam_key(key):
    import requests
    try:
        resp = requests.get("https://api.steampowered.com/ISteamWebAPIUtil/GetSupportedAPIList/v1/",
                            params={"key": key}, timeout=10)
        return None if resp.ok else f"Steam answered HTTP {resp.status_code}"
    except requests.RequestException as exc:
        return f"couldn't reach Steam ({type(exc).__name__})"


def _connect_message(exc):
    # psycopg2's errors are long; turn the common ones into a next step
    text = str(exc)
    if "password authentication failed" in text:
        return "the password was rejected."
    if "does not exist" in text and "role" in text:
        return "that PostgreSQL user doesn't exist."
    if "Connection refused" in text or "could not connect" in text or "timeout" in text.lower():
        return "nothing answered there. Is PostgreSQL running, and on that port?"
    return text.strip().splitlines()[0]


def setup_wizard():
    """Ask for whatever .env is missing, test each answer, and save it. Anything that already works
    is left alone, so with a filled-in .env (e.g. the one shipped to graders) it asks nothing."""
    import getpass
    import psycopg2
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=True)
    interactive = sys.stdin.isatty()
    print("\nSteamIntel setup", flush=True)

    # 1. Gemini (required): the AI that answers questions
    key = os.getenv("GEMINI_API_KEY", "")
    if not key and interactive:
        print("  The chat needs a Gemini API key (free): https://aistudio.google.com/apikey")
        key = _ask_secret("Gemini API key")
    if key:
        problem = _check_gemini_key(key)
        print(f"  Gemini key: {'OK' if not problem else 'saved, but it did not work: ' + problem}")
        _set_env("GEMINI_API_KEY", key)
    else:
        print("  Gemini key: missing. Add GEMINI_API_KEY to .env before starting the app.")

    # 2. Steam (optional): lets users link their Steam account for library-based recommendations
    key = os.getenv("STEAM_API_KEY", "")
    if not key and interactive:
        print("  Optional: a Steam Web API key lets users link their Steam account "
              "(https://steamcommunity.com/dev/apikey). Press Enter to skip.")
        key = _ask_secret("Steam Web API key")
    if key:
        problem = _check_steam_key(key)
        print(f"  Steam key: {'OK' if not problem else 'saved, but it did not work: ' + problem}")
        _set_env("STEAM_API_KEY", key)
    else:
        print("  Steam key: skipped. Everything works except linking a Steam account.")

    # 3. PostgreSQL: find a working login, then make sure the steamintel database exists
    url = os.getenv("DATABASE_URL", "")
    # only test a URL that's actually set: an empty one makes psycopg2 log in with defaults (your
    # Windows/Mac user name), which can succeed here and then leave DATABASE_URL unset for --restore
    for attempt in range(2 if url else 0):
        try:
            psycopg2.connect(url, connect_timeout=5).close()
            print("  Database: connected.")
            return 0
        except psycopg2.Error as exc:
            # PostgreSQL may just be stopped: start it if .env says where its data folder is
            if attempt or not os.getenv("PGDATA") or "Connection refused" not in str(exc):
                break
            print("  Starting PostgreSQL...", flush=True)
            (ROOT / "logs").mkdir(exist_ok=True)
            try:
                subprocess.run([_pg_tool("pg_ctl"), "-D", os.getenv("PGDATA"), "-l", str(ROOT / "logs" / "postgres.log"),
                                "-w", "start"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=60)
            except (OSError, subprocess.SubprocessError):
                break
    if not interactive:
        print("  Database: " + ("can't connect with DATABASE_URL in .env." if url else "no DATABASE_URL in .env.")
              + " Fix it, or run this in a terminal to be asked.")
        return 1

    print("  Now the PostgreSQL login (what you chose when installing PostgreSQL). Press Enter to keep a default.")
    # Windows installers make a "postgres" user; Homebrew on a Mac uses your Mac user name
    default_user = "postgres" if sys.platform == "win32" else getpass.getuser()
    for attempt in range(3):
        user = _ask("PostgreSQL user", default_user)
        password = getpass.getpass("  Password (blank if none; typing is hidden): ")
        host = _ask("Host", "localhost")
        port = _ask("Port", "5432")
        name = "steamintel"
        login = quote(user, safe="") + (":" + quote(password, safe="") if password else "")
        server_url = f"postgresql://{login}@{host}:{port}"
        try:
            conn = psycopg2.connect(server_url + "/postgres", connect_timeout=5)
            break
        except psycopg2.Error as exc:
            print(f"  Couldn't log in: {_connect_message(exc)}")
            default_user = user
            if "role" in str(exc) and "does not exist" in str(exc) and user != getpass.getuser():
                default_user = getpass.getuser()  # a PostgreSQL set up by hand usually uses your own user name
                print(f"  Try your own user name, {default_user}.")
    else:
        print("  Giving up for now. Run `python init.py --setup-only` again once PostgreSQL is running.")
        return 1

    conn.autocommit = True  # CREATE DATABASE can't run inside a transaction
    with conn.cursor() as cur:
        cur.execute("SELECT pg_encoding_to_char(encoding) FROM pg_database WHERE datname = %s", (name,))
        row = cur.fetchone()
        if row is None:
            # UTF8 so non-English game names fit; locale C so it works the same on every OS
            cur.execute(f'CREATE DATABASE "{name}" ENCODING \'UTF8\' TEMPLATE template0 LC_COLLATE \'C\' LC_CTYPE \'C\'')
            print(f"  Created the '{name}' database.")
        elif row[0] != "UTF8":
            print(f"  Warning: the existing '{name}' database is {row[0]}, not UTF8. Non-English game names will fail; "
                  "drop it and run this again to recreate it.")
        else:
            print(f"  Using the existing '{name}' database.")
        if not os.getenv("PGDATA"):
            try:  # lets start.py start PostgreSQL by itself; only a superuser may read this
                cur.execute("SHOW data_directory")
                _set_env("PGDATA", cur.fetchone()[0].replace("\\", "/"))
            except psycopg2.Error:
                pass
    conn.close()
    _set_env("DATABASE_URL", f"{server_url}/{name}")
    print("  Database: connected and saved to .env.")
    return 0


def normalize_genres(conn):
    from data_import_script import canonical_genre, load_genre_aliases

    aliases = load_genre_aliases()
    changed = 0
    with conn:
        with conn.cursor() as cur:
            cur.execute("SELECT genre_id, name FROM genre ORDER BY genre_id")
            original = cur.fetchall()
            cur.execute("SELECT setval(pg_get_serial_sequence('genre', 'genre_id'), "
                        "GREATEST(COALESCE(MAX(genre_id), 1), 1), MAX(genre_id) IS NOT NULL) FROM genre")
            for old_id, name in original:
                canonical = canonical_genre(name, aliases)
                if not canonical or canonical == name:
                    continue
                cur.execute("INSERT INTO genre (name) VALUES (%s) ON CONFLICT (name) DO NOTHING", (canonical,))
                cur.execute("SELECT genre_id FROM genre WHERE name = %s", (canonical,))
                new_id = cur.fetchone()[0]
                cur.execute("INSERT INTO game_genre (app_id, genre_id) "
                            "SELECT app_id, %s FROM game_genre WHERE genre_id = %s "
                            "ON CONFLICT DO NOTHING", (new_id, old_id))
                cur.execute("DELETE FROM game_genre WHERE genre_id = %s", (old_id,))
                cur.execute("DELETE FROM genre WHERE genre_id = %s", (old_id,))
                changed += 1
    return changed


def initialize(args):
    import psycopg2
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    url = os.getenv("DATABASE_URL", "postgresql://postgres@localhost:5432/steamintel")
    # no categories files: tags come from Steam's user tags via updater.py
    required_files = ("applications", "reviews", "developers", "publishers", "genres",
                      "application_developers", "application_publishers", "application_genres")
    conn = psycopg2.connect(url, connect_timeout=10)
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("SHOW server_encoding")
                if cur.fetchone()[0] != "UTF8":
                    raise ValueError("This dataset requires a UTF8 PostgreSQL database.")
        if args.restore:
            restore_snapshot(args.restore, url)
        with conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL search_path TO public")
                cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
                existing = {row[0] for row in cur.fetchall()} & set(TABLES)
                if existing and existing != set(TABLES):
                    raise ValueError("Incomplete schema. Missing tables: " + ", ".join(sorted(set(TABLES) - existing)))
                if not existing:
                    missing = [name + ".csv" for name in required_files if not (args.data_dir / (name + ".csv")).is_file()]
                    if missing:
                        raise ValueError("Missing CSV files in " + str(args.data_dir) + ": " + ", ".join(missing))
                    cur.execute((ROOT / "schema.sql").read_text(encoding="utf-8"))
                cur.execute("SELECT COUNT(*) FROM game")
                populated = cur.fetchone()[0] > 0
                if not populated and not args.reload:
                    for table in TABLES[1:]:
                        cur.execute(f"SELECT EXISTS (SELECT 1 FROM {table})")
                        if cur.fetchone()[0]:
                            raise ValueError("Partial data found with no games. --reload explicitly replaces existing table data.")
        if not populated or args.reload:
            missing = [name + ".csv" for name in required_files if not (args.data_dir / (name + ".csv")).is_file()]
            if missing:
                raise ValueError("Missing CSV files in " + str(args.data_dir) + ": " + ", ".join(missing))
            print("Loading all ten tables through the team's batched SQL INSERT importer.", flush=True)
            subprocess.run([sys.executable, str(ROOT / "data_import_script.py"), str(args.data_dir)], cwd=ROOT, check=True)
        else:
            print("Existing games found; preserving the loaded data. Use --reload only to replace it.", flush=True)
        changed = normalize_genres(conn)
        merged_companies = normalize_companies(conn)
        try:
            agent_url = setup_agent_role(conn, url)
            if _save_env("AGENT_DATABASE_URL", agent_url):
                print(f"Added AGENT_DATABASE_URL={agent_url} to .env (tool.py's read-only connection).", flush=True)
        except psycopg2.Error as exc:  # e.g. the account in DATABASE_URL may not create roles
            conn.rollback()
            print(f"Couldn't create the read-only agent account ({exc.pgerror or exc}). "
                  "tool.py will keep using DATABASE_URL in read-only mode.", flush=True)
        aliases_path = ROOT / "genre_aliases.json"
        canonical = set(json.loads(aliases_path.read_text(encoding="utf-8")))
        with conn:
            with conn.cursor() as cur:
                counts = {}
                for table in TABLES:
                    cur.execute(f"SELECT COUNT(*) FROM {table}")
                    counts[table] = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM game WHERE price_usd IS NULL")
                unknown_prices = cur.fetchone()[0]
                cur.execute("SELECT name FROM genre ORDER BY name")
                unmapped = [row[0] for row in cur.fetchall() if row[0] not in canonical]
        print(json.dumps({"table_counts": counts, "normalized_genre_rows": changed,
                          "merged_company_rows": merged_companies,
                          "unknown_usd_prices": unknown_prices, "unmapped_genres": unmapped}, indent=2, ensure_ascii=False))
        print("Ready for the PostgreSQL console demo. Run: psql -d steamintel -f queries.sql")
        if counts["tag"] == 0:
            print("Next, fill in user tags, current prices/reviews and new releases (needs internet, ~10 min):\n"
                  "  python updater.py --batch-size 250")
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data" / "steam_dataset_2025_csv")
    parser.add_argument("--setup-only", action="store_true", help="Install dependencies and create .env only")
    parser.add_argument("--skip-install", action="store_true", help="Reuse installed .venv dependencies")
    parser.add_argument("--reload", action="store_true", help="Replace existing table data using the team's importer")
    parser.add_argument("--restore", nargs="?", const=SNAPSHOT_URL, default=None, metavar="FILE_OR_URL",
                        help="Load the ready-made database instead of the CSVs (default: the GitHub release)")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--wizard", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.data_dir = args.data_dir.resolve()
    if args.wizard:
        return setup_wizard()
    if args.worker:
        initialize(args)
        return 0
    if sys.version_info < (3, 10):
        parser.error("Python 3.10 or newer is required")
    for filename in ("genre_aliases.json", "data_import_script.py", "schema.sql", "requirements.txt"):
        if not (ROOT / filename).is_file():
            parser.error("Missing project file: " + filename)
    python = ROOT / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if not python.exists():
        venv.EnvBuilder(with_pip=True).create(ROOT / ".venv")
    if not args.skip_install:
        subprocess.run([str(python), "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")], check=True)
    if not (ROOT / ".env").exists():
        shutil.copyfile(ROOT / ".env.example", ROOT / ".env")
    # the setup wizard: asks for the keys and the PostgreSQL login if .env doesn't have working ones yet
    wizard = subprocess.run([str(python), str(ROOT / "init.py"), "--wizard"], cwd=ROOT).returncode
    if wizard:
        return wizard
    if args.setup_only:
        print("\nSetup complete. Next: python init.py --restore   (then python start.py)")
        return 0
    return subprocess.run([str(python), str(ROOT / "init.py"), "--worker", "--data-dir", str(args.data_dir),
                           *(["--reload"] if args.reload else []),
                           *(["--restore", str(args.restore)] if args.restore else [])], cwd=ROOT).returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"Initialization failed: {exc}", file=sys.stderr)
        sys.exit(1)
