"""Settings and recipes kept on disk in the data/ folder.

Everything the bot needs to remember between restarts lives here:
the Gemini API key, the chosen models, the proxy list and the saved recipes.
"""
import json
import re
import threading
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
SETTINGS_FILE = DATA_DIR / "settings.json"
RECIPES_DIR = DATA_DIR / "recipes"
SHOTS_DIR = DATA_DIR / "screenshots"
ACCOUNTS_FILE = DATA_DIR / "accounts.json"

DEFAULTS = {
    "gemini_api_key": "",
    "main_model": "",
    "backup_model": "",
    "proxies": [],          # list of proxy strings exactly as the user typed them
    "active_proxy": None,   # index into proxies, or None for home internet
    "use_recipes": True,
    "last_profile": {},     # first/last name, date of birth from the previous sign up
    "site_guides": {},      # domain -> step-by-step notes for the AI, added from Telegram
    "auto_switch": False,   # move to the next proxy when the active one has no connection
    "dead_proxies": [],     # proxies that failed a connection test, waiting for the user to delete
}

_lock = threading.Lock()


def _ensure_dirs():
    for d in (DATA_DIR, RECIPES_DIR, SHOTS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def load() -> dict:
    _ensure_dirs()
    with _lock:
        if SETTINGS_FILE.exists():
            try:
                data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                data = {}
        else:
            data = {}
    merged = dict(DEFAULTS)
    merged.update(data)
    return merged


def save(data: dict) -> None:
    _ensure_dirs()
    with _lock:
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SETTINGS_FILE)


def get(key):
    return load().get(key, DEFAULTS.get(key))


def set(key, value) -> None:  # noqa: A001 (simple name on purpose)
    data = load()
    data[key] = value
    save(data)


# ---------------------------------------------------------------- proxies

def active_proxy_string():
    data = load()
    idx = data.get("active_proxy")
    proxies = data.get("proxies") or []
    if idx is None or idx < 0 or idx >= len(proxies):
        return None
    return proxies[idx]


# ---------------------------------------------------------------- recipes

def _domain_file(domain: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9.\-]", "_", domain.lower())
    return RECIPES_DIR / f"{safe}.json"


def load_recipe(domain: str):
    _ensure_dirs()
    f = _domain_file(domain)
    if not f.exists():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def save_recipe(domain: str, recipe: dict) -> None:
    _ensure_dirs()
    _domain_file(domain).write_text(
        json.dumps(recipe, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def list_recipes():
    _ensure_dirs()
    out = []
    for f in sorted(RECIPES_DIR.glob("*.json")):
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
            out.append((r.get("domain", f.stem), len(r.get("steps", []))))
        except json.JSONDecodeError:
            continue
    return out


def delete_recipe(domain: str) -> bool:
    f = _domain_file(domain)
    if f.exists():
        f.unlink()
        return True
    return False


# ---------------------------------------------------------------- site guides

DEFAULT_GUIDES_FILE = BASE_DIR / "site_guides.json"


def _default_guides() -> dict:
    if DEFAULT_GUIDES_FILE.exists():
        try:
            return json.loads(DEFAULT_GUIDES_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def all_guides() -> dict:
    """Built-in guides shipped with the bot, overridden by the user's own."""
    merged = {k.lower(): v for k, v in _default_guides().items() if not k.startswith("_")}
    merged.update({k.lower(): v for k, v in (load().get("site_guides") or {}).items()})
    return merged


def guide_for(domain: str):
    domain = domain.lower()
    for d, text in all_guides().items():
        if domain == d or domain.endswith("." + d):
            return text
    return None


# ---------------------------------------------------------------- saved accounts

def add_account(record: dict) -> None:
    _ensure_dirs()
    with _lock:
        items = []
        if ACCOUNTS_FILE.exists():
            try:
                items = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                items = []
        items.append(record)
        ACCOUNTS_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def list_accounts() -> list[dict]:
    if not ACCOUNTS_FILE.exists():
        return []
    try:
        return json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []


# ---------------------------------------------------------------- proxy list helpers

def mark_dead(raws) -> None:
    data = load()
    dead = data.get("dead_proxies") or []
    for r in raws:
        if r in data["proxies"] and r not in dead:
            dead.append(r)
    data["dead_proxies"] = dead
    save(data)


def mark_alive(raw: str) -> None:
    data = load()
    if raw in (data.get("dead_proxies") or []):
        data["dead_proxies"].remove(raw)
        save(data)


def remove_proxies(raws) -> int:
    """Delete proxies by value, keeping the active one selected if it survives."""
    data = load()
    proxies = data["proxies"]
    idx = data.get("active_proxy")
    active = proxies[idx] if idx is not None and 0 <= idx < len(proxies) else None
    gone = list(raws)
    data["proxies"] = [p for p in proxies if p not in gone]
    data["dead_proxies"] = [p for p in (data.get("dead_proxies") or []) if p not in gone]
    if active in data["proxies"]:
        data["active_proxy"] = data["proxies"].index(active)
    else:
        # the selected proxy was removed: fall back to the first remaining one, never silently to direct
        data["active_proxy"] = 0 if data["proxies"] and active is not None else None
    save(data)
    return len(proxies) - len(data["proxies"])
