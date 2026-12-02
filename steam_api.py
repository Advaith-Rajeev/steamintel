# Shared Steam API client. Every HTTP call to Steam goes through _get(), so spacing between
# requests and retrying after rate limits or server errors live in one place.
# Used by updater.py (refreshes the database) and tool.py (reads the user's library).

import json, os, re, time
import requests

USER_AGENT = "SteamIntel (student project)"
MIN_INTERVAL = float(os.getenv("STEAM_MIN_INTERVAL", "1.0"))  # seconds between requests in this process
MAX_INTERVAL = 5.0  # the most the gap grows to after repeated rate limits
MAX_RETRIES = 5
ITEMS_BATCH = 100  # games per GetItems request (Steam accepts at least 250; 100 keeps responses small)

_session = requests.Session()
_session.headers["User-Agent"] = USER_AGENT
_last_request = 0.0
# Current gap between requests. A 429 means we're going faster than Steam wants, so instead of
# retrying and then carrying on at the same pace (and hitting 429 again a minute later), the gap
# grows by half after each 429 and shrinks back slowly while requests succeed.
_interval = MIN_INTERVAL


class SteamHTTPError(RuntimeError):
    def __init__(self, status, url):
        super().__init__(f"Steam API returned HTTP {status} for {url}")
        self.status = status


def _get(url, params):
    global _last_request, _interval
    for attempt in range(MAX_RETRIES):
        wait = _last_request + _interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()

        try:
            resp = _session.get(url, params=params, timeout=30)
        except (requests.ConnectionError, requests.Timeout) as e:
            problem = type(e).__name__
        else:
            if resp.status_code == 200:
                _interval = max(MIN_INTERVAL, _interval * 0.97)  # ease back toward full speed
                return resp.json()
            if resp.status_code == 429:
                _interval = min(MAX_INTERVAL, _interval * 1.5)
                print(f"  Steam API: rate limited; now spacing requests {_interval:.1f}s apart")
            if resp.status_code not in (429, 500, 502, 503, 504):
                # 400/401/403/404: retrying won't help. Don't use raise_for_status(): its message
                # includes the full URL, API key and all, and tool.py passes errors on to Gemini.
                raise SteamHTTPError(resp.status_code, url)
            problem = f"HTTP {resp.status_code}"

        # rate limited or Steam is having trouble: wait longer each time (15s, 30s, 60s, ...)
        retry_after = resp.headers.get("Retry-After") if problem.startswith("HTTP") else None
        backoff = int(retry_after) if retry_after and retry_after.isdigit() else 15 * 2 ** attempt
        print(f"  Steam API: {problem}, retrying in {backoff}s ({attempt + 1}/{MAX_RETRIES})")
        time.sleep(backoff)

    raise RuntimeError(f"Steam API still failing after {MAX_RETRIES} attempts: {url}")


TAGS_PER_GAME = 20  # Steam's top user tags per game, most-voted first


def get_store_items(app_ids, details=False, tags=True):
    """Store data for up to 250 apps in one request, priced for the US store, in English.

    Returns {app_id: item}. Each item has 'success' (1 = live store page), 'is_free',
    'best_purchase_option' (price in cents, discount_pct), 'reviews' -> 'summary_filtered'
    (review_count, percent_positive), 'platforms' -> 'steam_deck_compat_category' and
    'tags' (the top user tags: [{tagid, weight}]).
    details=True also returns 'name', 'basic_info' (developers, publishers) and 'release'
    (dates), which a brand-new game needs and an existing one already has.
    tags=False leaves the tags out: they change slowly, so the updater only asks for them weekly.
    """
    request = {"include_reviews": True, "include_platforms": True}
    if tags:
        request["include_tag_count"] = TAGS_PER_GAME
    if details:
        request.update(include_basic_info=True, include_release=True)
    payload = {
        "ids": [{"appid": int(a)} for a in app_ids],
        "context": {"language": "english", "country_code": "US"},
        "data_request": request,
    }
    try:
        # compact JSON: the whole request travels in the URL, and Steam rejects long URLs
        data = _get("https://api.steampowered.com/IStoreBrowseService/GetItems/v1/",
                    {"input_json": json.dumps(payload, separators=(",", ":"))})
    except SteamHTTPError as e:
        if e.status != 414 or len(app_ids) < 2:
            raise
        # 414 URI Too Long: 7-digit app IDs make 250 of them too long for one URL; split in half
        half = len(app_ids) // 2
        return {**get_store_items(app_ids[:half], details, tags), **get_store_items(app_ids[half:], details, tags)}
    # key by 'id': unknown apps come back with appid 0 but keep the id we asked for
    return {item["id"]: item for item in data.get("response", {}).get("store_items", []) if "id" in item}


def get_tag_list():
    """Every Steam user tag: {tag_id: name}, e.g. {492: 'Indie', 1662: 'Survival'}."""
    data = _get("https://api.steampowered.com/IStoreService/GetTagList/v1/", {"language": "english"})
    return {t["tagid"]: t["name"] for t in data.get("response", {}).get("tags", [])}


def get_all_game_ids(api_key):
    """App IDs of every game on the Steam store (no DLC, software, videos). Needs a Web API key.

    About 4 requests: Steam returns up to 50,000 apps per page.
    """
    ids, last = [], 0
    while True:
        data = _get("https://api.steampowered.com/IStoreService/GetAppList/v1/",
                    {"key": api_key, "include_games": "true", "max_results": 50000, "last_appid": last})
        page = data.get("response", {})
        ids += [a["appid"] for a in page.get("apps", [])]
        if not page.get("have_more_results"):
            return ids
        last = page["last_appid"]


def get_owned_games(api_key, steam_id):
    """The user's owned games with total playtime in minutes (needs a Steam Web API key)."""
    data = _get("https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/",
                {"key": api_key, "steamid": steam_id, "include_appinfo": 1, "format": "json"})
    return data.get("response", {}).get("games", [])  # empty when the profile's game list is private


def get_recently_played(api_key, steam_id):
    """Games played in the last 2 weeks, with 'playtime_2weeks' in minutes."""
    data = _get("https://api.steampowered.com/IPlayerService/GetRecentlyPlayedGames/v1/",
                {"key": api_key, "steamid": steam_id, "format": "json"})
    return data.get("response", {}).get("games", [])


STEAM_ID64 = re.compile(r"7656119\d{10}")  # every personal SteamID64 is 17 digits starting 7656119


def parse_steam_profile(text, api_key=None):
    """The SteamID64 in whatever the user pasted, or ValueError with a message to show them.

    Accepts the ID itself (76561199133081910), a profile URL
    (https://steamcommunity.com/profiles/76561199133081910/), or a custom URL
    (https://steamcommunity.com/id/somename/), which Steam converts to the ID (needs api_key).
    """
    text = (text or "").strip()
    if STEAM_ID64.fullmatch(text):
        return text
    m = re.search(r"steamcommunity\.com/profiles/(\d+)", text)
    if m:
        if STEAM_ID64.fullmatch(m.group(1)):
            return m.group(1)
        raise ValueError("That profile link doesn't contain a valid Steam ID.")
    m = re.search(r"steamcommunity\.com/id/([^/?#\s]+)", text)
    if m:
        if not api_key:
            raise ValueError("Custom profile links need the server's Steam API key; paste the numeric Steam ID instead.")
        data = _get("https://api.steampowered.com/ISteamUser/ResolveVanityURL/v1/",
                    {"key": api_key, "vanityurl": m.group(1)})
        resp = data.get("response", {})
        if resp.get("success") == 1:
            return resp["steamid"]
        raise ValueError(f"No Steam profile found for '{m.group(1)}'.")
    raise ValueError("Paste your Steam profile link (steamcommunity.com/profiles/...) or your 17-digit Steam ID.")


def get_player_summary(api_key, steam_id):
    """Public profile info: personaname, avatarfull, profileurl, communityvisibilitystate (3 = public).
    None if no such account."""
    data = _get("https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/",
                {"key": api_key, "steamids": steam_id})
    players = data.get("response", {}).get("players", [])
    return players[0] if players else None
