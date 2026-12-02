# Shared Steam API client. Every HTTP call to Steam goes through _get(), so spacing between
# requests and retrying after rate limits or server errors live in one place.
# Used by updater.py (refreshes the database) and tool.py (reads the user's library).

import json, os, time
import requests

USER_AGENT = "SteamIntel (student project)"
MIN_INTERVAL = float(os.getenv("STEAM_MIN_INTERVAL", "1.0"))  # seconds between requests in this process
MAX_RETRIES = 5
ITEMS_BATCH = 100  # games per GetItems request (Steam accepts at least 250; 100 keeps responses small)

_session = requests.Session()
_session.headers["User-Agent"] = USER_AGENT
_last_request = 0.0


def _get(url, params):
    global _last_request
    for attempt in range(MAX_RETRIES):
        wait = _last_request + MIN_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()

        try:
            resp = _session.get(url, params=params, timeout=30)
        except (requests.ConnectionError, requests.Timeout) as e:
            problem = type(e).__name__
        else:
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code not in (429, 500, 502, 503, 504):
                # 400/401/403/404: retrying won't help. Don't use raise_for_status(): its message
                # includes the full URL, API key and all, and tool.py passes errors on to Gemini.
                raise RuntimeError(f"Steam API returned HTTP {resp.status_code} for {url}")
            problem = f"HTTP {resp.status_code}"

        # rate limited or Steam is having trouble: wait longer each time (15s, 30s, 60s, ...)
        retry_after = resp.headers.get("Retry-After") if problem.startswith("HTTP") else None
        backoff = int(retry_after) if retry_after and retry_after.isdigit() else 15 * 2 ** attempt
        print(f"  Steam API: {problem}, retrying in {backoff}s ({attempt + 1}/{MAX_RETRIES})")
        time.sleep(backoff)

    raise RuntimeError(f"Steam API still failing after {MAX_RETRIES} attempts: {url}")


def get_store_items(app_ids):
    """Store data for up to ITEMS_BATCH apps in one request, priced for the US store, in English.

    Returns {app_id: item}. Each item has 'success' (1 = live store page), 'is_free',
    'best_purchase_option' (price in cents, discount_pct), 'reviews' -> 'summary_filtered'
    (review_count, percent_positive) and 'platforms' -> 'steam_deck_compat_category'.
    """
    payload = {
        "ids": [{"appid": int(a)} for a in app_ids],
        "context": {"language": "english", "country_code": "US"},
        "data_request": {"include_reviews": True, "include_platforms": True},
    }
    data = _get("https://api.steampowered.com/IStoreBrowseService/GetItems/v1/",
                {"input_json": json.dumps(payload)})
    # key by 'id': unknown apps come back with appid 0 but keep the id we asked for
    return {item["id"]: item for item in data.get("response", {}).get("store_items", []) if "id" in item}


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
