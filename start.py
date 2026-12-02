"""Start SteamIntel with one command: the database (if it isn't running), the API, and the app window.

    python start.py              # opens SteamIntel in its own app window
    python start.py --browser    # opens it in a normal browser tab instead
    python start.py --no-open    # just run the server (http://localhost:8000)

Press Ctrl+C to stop. If this script started PostgreSQL, it stops it again on the way out.
Run `python init.py --setup-only` and `python init.py --restore` once first (see README.md).
"""
import argparse
import glob
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parent
FRONTEND = ROOT / "frontend"
DIST = FRONTEND / "dist"
VENV_PYTHON = ROOT / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def run_in_venv():
    # re-run under the project's .venv (made by init.py), where fastapi, uvicorn and the rest are installed
    if not VENV_PYTHON.exists():
        sys.exit("SteamIntel isn't set up in this folder yet. First run:\n"
                 "    python init.py --setup-only     (then fill in .env)\n"
                 "    python init.py --restore\n"
                 "and then python start.py again.")
    if Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        sys.exit(subprocess.call([str(VENV_PYTHON), str(ROOT / "start.py"), *sys.argv[1:]]))


def database_up():
    import psycopg2
    try:
        psycopg2.connect(os.getenv("DATABASE_URL", "postgresql://postgres@localhost:5432/steamintel"),
                         connect_timeout=3).close()
        return True
    except psycopg2.OperationalError:
        return False


def find_pg_ctl():
    found = shutil.which("pg_ctl")
    if found:
        return found
    candidates = sorted(glob.glob(r"C:\Program Files\PostgreSQL\*\bin\pg_ctl.exe"), reverse=True)  # newest first
    return candidates[0] if candidates else None


def start_database():
    """Start PostgreSQL from PGDATA in .env if it isn't running. Returns (pg_ctl, data folder) if we started it."""
    if database_up():
        return None
    pgdata, pg_ctl = os.getenv("PGDATA"), find_pg_ctl()
    if not pgdata or not pg_ctl:
        sys.exit("Can't reach the database. Start PostgreSQL, or set PGDATA in .env to its data folder "
                 "so start.py can start it for you.")
    print("Starting PostgreSQL...", flush=True)
    (ROOT / "logs").mkdir(exist_ok=True)
    # stdin/stdout/stderr go nowhere, so the server it leaves running doesn't hold on to this console
    subprocess.run([pg_ctl, "-D", pgdata, "-l", str(ROOT / "logs" / "postgres.log"), "-w", "start"],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    if not database_up():
        sys.exit("PostgreSQL didn't start; see logs/postgres.log.")
    return pg_ctl, pgdata


def ensure_frontend():
    """The built app ships in frontend/dist. Rebuild it only if Node is installed and the sources are newer."""
    npm = shutil.which("npm")
    sources = [p for p in FRONTEND.iterdir() if p.is_file() and p.suffix in (".ts", ".html", ".css")]
    sources += list((FRONTEND / "public").iterdir())
    built = DIST / "index.html"
    stale = not built.exists() or max(p.stat().st_mtime for p in sources) > built.stat().st_mtime
    if stale and npm:
        print("Building the app...", flush=True)
        if not (FRONTEND / "node_modules").exists():
            subprocess.run([npm, "ci"], cwd=FRONTEND, check=True)
        subprocess.run([npm, "run", "build"], cwd=FRONTEND, check=True)
    elif not built.exists():
        sys.exit("frontend/dist is missing. Install Node.js 22.12+ so start.py can build it, "
                 "or get the repo again (it ships with the app already built).")


def find_app_browser():
    # Edge and Chrome can open a page as a standalone app window (no tabs or address bar) with --app=
    names = ["msedge", "chrome", "google-chrome", "chromium", "brave"]
    paths = [shutil.which(n) for n in names]
    paths += [os.path.expandvars(p) for p in (
        r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
        r"%LocalAppData%\Google\Chrome\Application\chrome.exe")]
    return next((p for p in paths if p and os.path.isfile(p)), None)


def open_when_ready(url, as_app):
    for _ in range(60):  # wait up to 30 s for the server to answer
        try:
            urllib.request.urlopen(url + "/api/health", timeout=2)
            break
        except Exception:
            time.sleep(0.5)
    browser = find_app_browser() if as_app else None
    if browser:
        subprocess.Popen([browser, f"--app={url}", "--window-size=1280,860"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        webbrowser.open(url)
    print(f"SteamIntel is running at {url}  (Ctrl+C to stop)", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--browser", action="store_true", help="open in a normal browser tab, not an app window")
    parser.add_argument("--no-open", action="store_true", help="don't open anything; just run the server")
    args = parser.parse_args()

    run_in_venv()
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    if not os.getenv("GEMINI_API_KEY"):
        sys.exit("GEMINI_API_KEY is missing from .env. Run `python init.py --setup-only` and fill in .env first.")

    started_db = start_database()
    ensure_frontend()
    url = f"http://localhost:{args.port}"
    if not args.no_open:
        threading.Thread(target=open_when_ready, args=(url, not args.browser), daemon=True).start()
    os.chdir(ROOT)
    import uvicorn
    try:
        uvicorn.run("api:app", host="127.0.0.1", port=args.port, log_level="warning")
    finally:
        if started_db:
            print("Stopping PostgreSQL...", flush=True)
            subprocess.run([started_db[0], "-D", started_db[1], "stop", "-m", "fast"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
