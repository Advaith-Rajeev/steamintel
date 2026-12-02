# Reads the user's Steam library from the Steam client's own files on this PC, so the library and
# recommendation tools work without a Steam Web API key (the proposal's "your local computer files").
#
# What the local files have: every game this account has played on this PC, with total playtime,
# playtime in the last 2 weeks and when it was last played (userdata/<account>/config/localconfig.vdf),
# plus names of installed games (steamapps/appmanifest_*.acf). What they don't have: games you own
# but never launched here, so the Web API (steam_api.get_owned_games) is still preferred when set up.

import os
import re
import sys
from pathlib import Path

STEAM_ID64_BASE = 76561197960265728  # SteamID64 = this + the 32-bit account ID used in userdata/

_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|([{}])')


def parse_vdf(text):
    """Parse Valve's KeyValues text format ("key" "value" / "key" { ... }) into nested dicts.

    Keys are case-insensitive in Steam's files ("Playtime" vs "playtime"), so they're lowercased.
    """
    stack = [{}]
    key = None
    for quoted, brace in (m.groups() for m in _TOKEN.finditer(text)):
        if brace == "{":
            child = {}
            stack[-1][(key or "").lower()] = child
            stack.append(child)
            key = None
        elif brace == "}":
            if len(stack) > 1:
                stack.pop()
            key = None
        elif key is None:
            key = quoted
        else:
            stack[-1][key.lower()] = quoted.replace('\\\\', '\\')
            key = None
    return stack[0]


def find_steam_dir():
    """The Steam install folder, or None if Steam isn't installed (or this isn't Windows/Linux/macOS)."""
    if os.getenv("STEAM_PATH"):
        return Path(os.environ["STEAM_PATH"])
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                return Path(winreg.QueryValueEx(key, "SteamPath")[0])
        except OSError:
            pass
        candidates = [Path(r"C:\Program Files (x86)\Steam")]
    elif sys.platform == "darwin":
        candidates = [Path.home() / "Library/Application Support/Steam"]
    else:
        candidates = [Path.home() / ".steam/steam", Path.home() / ".local/share/Steam"]
    return next((p for p in candidates if p.exists()), None)


def _account_dir(steam_dir, steam_id=None):
    userdata = steam_dir / "userdata"
    if not userdata.exists():
        return None
    if steam_id and str(steam_id).isdigit():
        wanted = userdata / str(int(steam_id) - STEAM_ID64_BASE)
        if wanted.exists():
            return wanted
    # otherwise the account that used Steam most recently on this PC
    accounts = [d for d in userdata.iterdir() if d.is_dir() and (d / "config" / "localconfig.vdf").exists()]
    return max(accounts, key=lambda d: (d / "config" / "localconfig.vdf").stat().st_mtime, default=None)


def _installed_names(steam_dir):
    names = {}
    folders = parse_vdf((steam_dir / "steamapps" / "libraryfolders.vdf").read_text(encoding="utf-8", errors="replace")) \
        if (steam_dir / "steamapps" / "libraryfolders.vdf").exists() else {}
    paths = [Path(v["path"]) for v in folders.get("libraryfolders", {}).values() if isinstance(v, dict) and "path" in v]
    for lib in paths or [steam_dir]:
        for manifest in (lib / "steamapps").glob("appmanifest_*.acf"):
            state = parse_vdf(manifest.read_text(encoding="utf-8", errors="replace")).get("appstate", {})
            if state.get("appid", "").isdigit():
                names[int(state["appid"])] = state.get("name")
    return names


def read_library(steam_id=None):
    """Games this Steam account has played on this PC: [{appid, name, playtime_minutes,
    playtime_2weeks_minutes, last_played}], most played first. Empty list if Steam isn't found.

    name is None for games that aren't installed; callers can look it up in the database.
    """
    steam_dir = find_steam_dir()
    account = _account_dir(steam_dir, steam_id) if steam_dir else None
    if account is None:
        return []
    config = parse_vdf((account / "config" / "localconfig.vdf").read_text(encoding="utf-8", errors="replace"))
    apps = (config.get("userlocalconfigstore", {}).get("software", {}).get("valve", {})
            .get("steam", {}).get("apps", {}))
    names = _installed_names(steam_dir)
    games = []
    for appid, info in apps.items():
        if not (appid.isdigit() and isinstance(info, dict)):
            continue
        played = int(info.get("playtime", 0) or 0)
        last = int(info.get("lastplayed", 0) or 0)
        if played or last:  # entries with neither are settings for tools/DLC, not played games
            games.append({"appid": int(appid), "name": names.get(int(appid)), "playtime_minutes": played,
                          "playtime_2weeks_minutes": int(info.get("playtime2wks", 0) or 0), "last_played": last})
    return sorted(games, key=lambda g: g["playtime_minutes"], reverse=True)
