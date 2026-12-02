"""Run updater.py automatically overnight, while the computer is idle, at low priority.

    python schedule_updater.py install            # register the nightly Windows scheduled task
    python schedule_updater.py install --print    # show what would be registered, change nothing
    python schedule_updater.py status             # last run, result, next run
    python schedule_updater.py remove             # unregister it
    python schedule_updater.py run                # what the task runs (also fine by hand)

How it stays out of the way:
  - Runs daily at --time (default 3:00 AM), but only once the PC has been idle for 10 minutes.
    If you come back, Windows stops it, and it starts again the next time the PC is idle.
    That's safe because updater.py saves every batch and continues where it stopped.
  - Below-normal CPU priority, no console window, and it doesn't run on battery.
  - Missed the time because the PC was off or asleep? It runs at the next idle chance.
  - Each night it refreshes the --limit most out-of-date games (default 22,000, about 4 minutes),
    so the whole catalog is refreshed about once a week instead of in one long run.
  - If the database server isn't running, it starts it (needs PGDATA in .env) and stops it afterwards.
  - Output goes to logs/updater.log.
"""
import argparse
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
DB_URL = os.getenv("DATABASE_URL", "postgresql://postgres@localhost:5432/steamintel")
PGDATA = os.getenv("PGDATA")  # e.g. C:\Users\you\db412; lets the nightly run start the server itself
TASK_NAME = "SteamIntel nightly update"
LOG = ROOT / "logs" / "updater.log"
LOG_MAX_BYTES = 1_000_000  # keep about a month of nightly logs, then start a new file


def _log(message):
    LOG.parent.mkdir(exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}\n")


def _db_ready():
    try:
        psycopg2.connect(DB_URL, connect_timeout=5).close()
        return True
    except psycopg2.OperationalError:
        return False


def _pg_ctl():
    found = shutil.which("pg_ctl")
    if found:
        return found
    # the scheduled task may not have the same PATH as your terminal
    for bin_dir in sorted(Path(r"C:\Program Files\PostgreSQL").glob("*/bin"), reverse=True):
        if (bin_dir / "pg_ctl.exe").exists():
            return str(bin_dir / "pg_ctl.exe")
    return None


def run(args):
    if LOG.exists() and LOG.stat().st_size > LOG_MAX_BYTES:
        LOG.replace(LOG.with_suffix(".old.log"))
    _log(f"nightly update starting (limit {args.limit}, stale after {args.stale_days} day)")

    started_db = False
    if not _db_ready():
        pg_ctl = _pg_ctl()
        if not (PGDATA and pg_ctl):
            _log("database isn't running, and PGDATA isn't set in .env (or pg_ctl wasn't found), "
                 "so it can't be started. Skipping tonight.")
            return 1
        _log(f"database isn't running; starting it from {PGDATA}")
        subprocess.run([pg_ctl, "start", "-D", PGDATA, "-l", str(Path(PGDATA) / "server.log"), "-w"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        started_db = _db_ready()
        if not started_db:
            _log("couldn't start the database; see server.log in PGDATA. Skipping tonight.")
            return 1

    # below-normal priority so anything you start (games, browser) gets the CPU first
    priority = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    with LOG.open("a", encoding="utf-8") as out:
        result = subprocess.run(
            [sys.executable, "-u", str(ROOT / "updater.py"),
             "--limit", str(args.limit), "--stale-days", str(args.stale_days)],
            cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, creationflags=priority)
    _log(f"updater finished with exit code {result.returncode}")

    if started_db:  # leave things as we found them: don't keep a server running you didn't start
        subprocess.run([_pg_ctl(), "stop", "-D", PGDATA, "-m", "fast", "-w"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        _log("stopped the database again")
    return result.returncode


def _ps_quote(text):
    return "'" + str(text).replace("'", "''") + "'"  # PowerShell single-quoted string


def install_script(args):
    # pythonw.exe runs Python without opening a console window in the middle of the night
    python = Path(sys.executable)
    pythonw = python.with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else python
    task_args = f'"{ROOT / "schedule_updater.py"}" run --limit {args.limit} --stale-days {args.stale_days}'
    return f"""
$action = New-ScheduledTaskAction -Execute {_ps_quote(exe)} -Argument {_ps_quote(task_args)} -WorkingDirectory {_ps_quote(ROOT)}
$trigger = New-ScheduledTaskTrigger -Daily -At {_ps_quote(args.time)}
$settings = New-ScheduledTaskSettingsSet -RunOnlyIfIdle -IdleDuration (New-TimeSpan -Minutes 10) `
    -IdleWaitTimeout (New-TimeSpan -Hours 4) -RestartOnIdle -StartWhenAvailable `
    -Priority 7 -ExecutionTimeLimit (New-TimeSpan -Hours 2) -MultipleInstances IgnoreNew
$settings.IdleSettings.StopOnIdleEnd = $true
Register-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} -Action $action -Trigger $trigger -Settings $settings `
    -Description 'Refreshes SteamIntel prices, reviews and Steam Deck status from the Steam API (updater.py).' -Force | Out-Null
"""


def _powershell(script):
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["install", "remove", "status", "run"])
    parser.add_argument("--time", default="3:00AM", help="when to start each night (default 3:00AM)")
    parser.add_argument("--limit", type=int, default=22000,
                        help="games to refresh per night (default 22,000: the catalog once a week)")
    parser.add_argument("--stale-days", type=int, default=1,
                        help="only refresh games older than this many days (default 1)")
    parser.add_argument("--print", action="store_true", help="with install: print the PowerShell, change nothing")
    args = parser.parse_args()

    if args.action == "run":
        return run(args)

    if sys.platform != "win32":
        print("Scheduling is Windows-only here. On macOS/Linux add a cron line instead, e.g.:\n"
              f"  0 3 * * *  cd '{ROOT}' && '{sys.executable}' schedule_updater.py run")
        return 1

    if args.action == "install":
        script = install_script(args)
        if args.print:
            print(script)
            return 0
        if not PGDATA:
            print("Note: PGDATA isn't set in .env, so the nightly run can't start the database itself.\n"
                  "Either keep the server running, or add e.g. PGDATA=C:\\Users\\you\\db412 to .env.")
        result = _powershell(script)
        if result.returncode:
            print(result.stderr.strip())
            return 1
        print(f"Installed '{TASK_NAME}': daily at {args.time} once the PC is idle, {args.limit:,} games per night.\n"
              f"Log: {LOG}\nCheck it with: python schedule_updater.py status")
        return 0

    if args.action == "remove":
        result = _powershell(f"Unregister-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} -Confirm:$false")
        print(result.stderr.strip() or f"Removed '{TASK_NAME}'.")
        return result.returncode

    result = _powershell(f"""
$t = Get-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} -ErrorAction SilentlyContinue
if (-not $t) {{ 'Not installed. Run: python schedule_updater.py install'; exit }}
$i = $t | Get-ScheduledTaskInfo
"State:       " + $t.State
"Last run:    " + $(if ($i.LastRunTime.Year -gt 2000) {{ $i.LastRunTime }} else {{ 'never' }})
"Last result: " + $(if ($i.LastTaskResult -eq 0) {{ 'success' }} elseif ($i.LastTaskResult -eq 267011) {{ 'not run yet' }} else {{ 'code ' + $i.LastTaskResult }})
"Next run:    " + $i.NextRunTime
""")
    print(result.stdout.strip() or result.stderr.strip())
    if LOG.exists():
        print(f"\nLast lines of {LOG}:")
        print("".join(LOG.read_text(encoding="utf-8").splitlines(keepends=True)[-5:]).rstrip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
