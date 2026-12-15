"""Settings and recipes kept on disk in the data/ folder.

Everything the bot needs to remember between restarts lives here:
the Gemini API key, the chosen models, the proxy list and the saved recipes.
"""
import json
import re
import threading
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
SETTINGS_FILE = DATA_DIR / "settings.json"
RECIPES_DIR = DATA_DIR / "recipes"
SHOTS_DIR = DATA_DIR / "screenshots"
ACCOUNTS_FILE = DATA_DIR / "accounts.json"
ID_PHOTO_FILE = DATA_DIR / "id_photo.jpg"

DEFAULTS = {
    "gemini_api_key": "",
    "main_model": "",
    "backup_model": "",
    "proxies": [],          # list of proxy strings exactly as the user typed them
    "active_proxy": None,   # index into proxies, or None for home internet
    "use_recipes": True,
    "last_profile": {},     # first/last name, date of birth from the previous sign up
    "last_referral": "",    # referral / invite code from the previous sign up
    "last_url": "",         # site link from the previous sign up
    "auto_saved_details": False,  # auto-fill saved name/dob/id_photo/referral and start right after email
    "site_guides": {},      # domain -> step-by-step notes for the AI, added from Telegram
    "auto_switch": False,   # move to the next proxy when the active one has no connection
    "dead_proxies": [],     # proxies that failed a connection test, waiting for the user to delete
    "proxy_cooldowns": {},  # proxy string -> unix timestamp when cooldown ends
    "proxy_fail_counts": {},  # proxy string -> consecutive failed check rounds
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


def proxy_cooldown_remaining(raw: str, data: dict | None = None, now: float | None = None) -> int:
    """Seconds remaining in cooldown for a proxy, or 0 if ready to use."""
    if not raw:
        return 0
    data = load() if data is None else data
    until = (data.get("proxy_cooldowns") or {}).get(raw)
    if not until:
        return 0
    rem = int(until - (time.time() if now is None else now))
    return rem if rem > 0 else 0


def set_proxy_cooldown(raw: str, seconds: int) -> None:
    """Put a proxy on cooldown for `seconds` and prune expired entries."""
    if not raw or seconds <= 0:
        return
    now = time.time()
    data = load()
    proxies = data.get("proxies") or []
    cooldowns = {k: v for k, v in (data.get("proxy_cooldowns") or {}).items()
                 if v > now and k in proxies}
    cooldowns[raw] = now + seconds
    data["proxy_cooldowns"] = cooldowns
    save(data)


def clear_proxy_cooldown(raw: str) -> None:
    """Remove cooldown from a proxy (used when the user manually selects it)."""
    if not raw:
        return
    data = load()
    cooldowns = data.get("proxy_cooldowns") or {}
    if raw in cooldowns:
        cooldowns.pop(raw, None)
        data["proxy_cooldowns"] = cooldowns
        save(data)


def record_proxy_fail(raw: str) -> int:
    """Increment consecutive failure count for a proxy and return the new count."""
    if not raw:
        return 0
    data = load()
    counts = dict(data.get("proxy_fail_counts") or {})
    counts[raw] = int(counts.get(raw, 0)) + 1
    data["proxy_fail_counts"] = counts
    save(data)
    return counts[raw]


def reset_proxy_fail(raw: str) -> None:
    """Clear consecutive failure count when a proxy succeeds."""
    if not raw:
        return
    data = load()
    counts = dict(data.get("proxy_fail_counts") or {})
    if raw in counts:
        counts.pop(raw, None)
        data["proxy_fail_counts"] = counts
        save(data)


def next_available_proxy_index(after_raw: str | None = None, data: dict | None = None) -> int | None:
    """Index of the next proxy not on cooldown (wrapping around), or None if all are cooling down."""
    data = load() if data is None else data
    proxies = data.get("proxies") or []
    if not proxies:
        return None
    now = time.time()
    start = (proxies.index(after_raw) + 1) % len(proxies) if after_raw in proxies else 0
    for offset in range(len(proxies)):
        idx = (start + offset) % len(proxies)
        if proxy_cooldown_remaining(proxies[idx], data, now) == 0:
            return idx
    return None


def soonest_available_proxy(data: dict | None = None) -> tuple[int, int] | None:
    """Return (index, remaining_seconds) for the proxy that will come off cooldown soonest."""
    data = load() if data is None else data
    proxies = data.get("proxies") or []
    if not proxies:
        return None
    now = time.time()
    best = None
    for idx, p in enumerate(proxies):
        rem = proxy_cooldown_remaining(p, data, now)
        if best is None or rem < best[1]:
            best = (idx, rem)
    return best


# ---------------------------------------------------------------- recipes

MAX_RECIPE_VARIANTS = 8


def _domain_file(domain: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9.\-]", "_", domain.lower())
    return RECIPES_DIR / f"{safe}.json"


def _steps_signature(steps: list[dict]) -> str:
    sig = [
        (st.get("action"), st.get("locator"), st.get("value", ""), st.get("key", ""))
        for st in (steps or [])
    ]
    return json.dumps(sig, sort_keys=True, ensure_ascii=False)


def _extract_variants(r: dict | None) -> list[dict]:
    if not isinstance(r, dict):
        return []
    if isinstance(r.get("variants"), list):
        return [v for v in r["variants"] if isinstance(v, dict) and v.get("steps")]
    if isinstance(r.get("steps"), list) and r["steps"]:
        return [{"saved_at": r.get("saved_at", ""), "steps": r["steps"]}]
    return []


def load_recipe(domain: str):
    _ensure_dirs()
    f = _domain_file(domain)
    if not f.exists():
        return None
    try:
        r = json.loads(f.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    variants = _extract_variants(r)
    if not variants:
        return None
    r["variants"] = variants
    r["steps"] = variants[-1]["steps"]
    return r


def save_recipe(domain: str, recipe: dict) -> None:
    _ensure_dirs()
    _domain_file(domain).write_text(
        json.dumps(recipe, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def add_recipe_variant(domain: str, start_url: str, steps: list[dict]) -> tuple[int, bool]:
    """Save a successful step sequence without erasing other working variants for this site."""
    _ensure_dirs()
    if not steps:
        return 0, False
    existing = load_recipe(domain) or {"domain": domain}
    variants = _extract_variants(existing)
    sig = _steps_signature(steps)
    now_str = time.strftime("%Y-%m-%d %H:%M")

    is_new = True
    kept = []
    for v in variants:
        if _steps_signature(v.get("steps", [])) == sig:
            is_new = False
            continue
        kept.append(v)
    kept.append({"saved_at": now_str, "steps": steps})
    kept = kept[-MAX_RECIPE_VARIANTS:]

    record = {
        "domain": domain,
        "start_url": start_url or existing.get("start_url", ""),
        "saved_at": now_str,
        "variants": kept,
        "steps": kept[-1]["steps"],
    }
    save_recipe(domain, record)
    return len(kept), is_new


def list_recipes():
    _ensure_dirs()
    out = []
    for f in sorted(RECIPES_DIR.glob("*.json")):
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
            vs = _extract_variants(r)
            if not vs:
                continue
            counts = [len(v["steps"]) for v in vs]
            step_txt = f"{min(counts)}–{max(counts)} steps" if min(counts) != max(counts) else f"{counts[0]} steps"
            flow_txt = f"{len(vs)} flow" + ("s" if len(vs) != 1 else "")
            out.append((r.get("domain", f.stem), f"{flow_txt}, {step_txt}"))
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
    data["proxy_cooldowns"] = {k: v for k, v in (data.get("proxy_cooldowns") or {}).items()
                               if k in data["proxies"]}
    data["proxy_fail_counts"] = {k: v for k, v in (data.get("proxy_fail_counts") or {}).items()
                                 if k in data["proxies"]}
    if active in data["proxies"]:
        data["active_proxy"] = data["proxies"].index(active)
    elif data["proxies"] and active is not None:
        # the selected proxy was removed: fall back to a remaining one, never silently to direct
        nxt = next_available_proxy_index(None, data)
        data["active_proxy"] = nxt if nxt is not None else 0
    else:
        data["active_proxy"] = None
    save(data)
    return len(proxies) - len(data["proxies"])

# ---------------------------------------------------------------- saved ID photo

def save_id_photo(photo_bytes: bytes) -> str:
    """Save the user's ID photo to disk (reused automatically in both upload slots)."""
    _ensure_dirs()
    with _lock:
        tmp = ID_PHOTO_FILE.with_suffix(".tmp")
        tmp.write_bytes(photo_bytes)
        tmp.replace(ID_PHOTO_FILE)
    return str(ID_PHOTO_FILE)


def get_id_photo_path() -> str | None:
    """Return the path to the saved ID photo if it exists, otherwise None."""
    if ID_PHOTO_FILE.exists() and ID_PHOTO_FILE.stat().st_size > 0:
        return str(ID_PHOTO_FILE)
    return None


def has_id_photo() -> bool:
    return get_id_photo_path() is not None


def delete_id_photo() -> bool:
    """Delete the saved ID photo from disk. Returns True if a file was removed."""
    with _lock:
        if ID_PHOTO_FILE.exists():
            ID_PHOTO_FILE.unlink()
            return True
    return False
