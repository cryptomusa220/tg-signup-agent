"""Settings and recipes kept on disk in the data/ folder.

Everything the bot needs to remember between restarts lives here:
the Gemini API key, the chosen models, the proxy list and the saved recipes.
"""
import contextvars
import json
import re
import shutil
import threading
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
SETTINGS_FILE = DATA_DIR / "settings.json"
RECIPES_DIR = DATA_DIR / "recipes"
SHOTS_DIR = DATA_DIR / "screenshots"
ACCOUNTS_FILE = DATA_DIR / "accounts.json"
EMAILS_FILE = DATA_DIR / "backup_emails.json"
ID_PHOTO_FILE = DATA_DIR / "id_photo.jpg"
ID_PHOTOS_DIR = DATA_DIR / "id_photos"

DEFAULTS = {
    "gemini_api_key": "",
    "main_model": "",
    "backup_model": "",
    "proxies": [],          # list of proxy strings exactly as the user typed them
    "active_proxy": None,   # index into proxies, or None for home internet
    "use_recipes": True,
    "last_profile": {},     # first/last name, date of birth from the previous sign up
    "id_photos": [],        # saved ID photos (primary + backup photos)
    "active_id_photo": "",  # id of preferred/active ID photo
    "verify_method": "id_photo",  # "id_photo" or "card"
    "gmail_address": "",          # main Gmail inbox for auto OTP reading
    "gmail_app_password": "",     # 16-char Gmail App Password (IMAP)
    "gmail_auto_otp": True,       # auto-read 6-digit verification codes from Gmail
    "use_backup_emails": True,    # auto-pick from backup emails pool (Off = ask email & code manually)
    "id_photo_cooldowns": {},  # photo_id -> unix timestamp when 5-day cooldown ends
    "last_card": {},        # credit card details for age confirmation from the previous sign up
    "cards": [],            # saved credit cards (primary + backup cards)
    "card_cooldowns": {},   # card digits -> unix timestamp when 10-day cooldown ends
    "last_referral": "",    # referral / invite code from the previous sign up
    "last_url": "",         # site link from the previous sign up
    "auto_saved_details": False,  # auto-fill saved name/dob/id_photo/referral and start right after email
    "pc_browser": "chrome",  # on PC: "chrome", "brave", or "edge"
    "pc_fresh_chrome_profile": False,  # on PC, create a brand-new realistic profile folder for every job
    "site_guides": {},      # domain -> step-by-step notes for the AI, added from Telegram
    "auto_switch": False,   # move to the next proxy when the active one has no connection
    "require_proxy": False,  # block direct Wi-Fi/mobile IP if no proxy is active
    "dead_proxies": [],     # proxies that failed a connection test, waiting for the user to delete
    "proxy_cooldowns": {},  # proxy string -> unix timestamp when cooldown ends
    "proxy_fail_counts": {},  # proxy string -> consecutive failed check rounds
    "approved_users": {},     # str(uid) -> {"name", "username", "approved_at"}
    "pending_users": {},      # str(uid) -> {"name", "username", "requested_at"}
    "blocked_users": {},      # str(uid) -> {"name", "username", "blocked_at"}
    "active_recipe": "",      # selected recipe domain (empty = none selected)
    "site_last_details": {},  # domain -> {"data": {...}, "notes": [...]} saved per recipe/site
}

GLOBAL_KEYS = frozenset({
    "gemini_api_key", "main_model", "backup_model",
    "proxies", "active_proxy", "auto_switch", "require_proxy",
    "dead_proxies", "proxy_cooldowns", "proxy_fail_counts",
    "approved_users", "pending_users", "blocked_users",
    "site_guides", "pc_browser", "pc_fresh_chrome_profile",
})

_CURRENT_USER: contextvars.ContextVar[int | None] = contextvars.ContextVar("tg_current_user", default=None)
_lock = threading.Lock()


def set_current_user(uid: int | None) -> None:
    """Bind per-user storage scope (None = Admin/global data/, int = isolated data/users/<uid>/)."""
    _CURRENT_USER.set(uid)


def get_current_user() -> int | None:
    return _CURRENT_USER.get()


def _user_base_dir() -> Path:
    uid = _CURRENT_USER.get()
    if uid is None:
        return DATA_DIR
    return DATA_DIR / "users" / str(uid)


def _user_settings_file() -> Path:
    return _user_base_dir() / "user_settings.json"


def _recipes_dir() -> Path:
    return _user_base_dir() / "recipes"


def _accounts_file() -> Path:
    return _user_base_dir() / "accounts.json"


def _emails_file() -> Path:
    return _user_base_dir() / "backup_emails.json"


def _id_photos_dir() -> Path:
    return _user_base_dir() / "id_photos"


def _legacy_id_photo_file() -> Path:
    return _user_base_dir() / "id_photo.jpg"


def _ensure_dirs():
    for d in (DATA_DIR, RECIPES_DIR, SHOTS_DIR, ID_PHOTOS_DIR, _user_base_dir(), _recipes_dir(), _id_photos_dir()):
        d.mkdir(parents=True, exist_ok=True)


def _read_json_dict(path: Path) -> dict:
    if path.exists():
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return {}


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def load() -> dict:
    _ensure_dirs()
    uid = _CURRENT_USER.get()
    with _lock:
        gdata = _read_json_dict(SETTINGS_FILE)
        udata = _read_json_dict(_user_settings_file()) if uid is not None else None
    merged = dict(DEFAULTS)
    if uid is None:
        merged.update(gdata)
    else:
        for k in GLOBAL_KEYS:
            if k in gdata:
                merged[k] = gdata[k]
        for k, v in (udata or {}).items():
            if k not in GLOBAL_KEYS:
                merged[k] = v
    return merged


def save(data: dict) -> None:
    _ensure_dirs()
    uid = _CURRENT_USER.get()
    with _lock:
        if uid is None:
            _write_json_atomic(SETTINGS_FILE, data)
        else:
            u_only = {k: v for k, v in data.items() if k not in GLOBAL_KEYS}
            _write_json_atomic(_user_settings_file(), u_only)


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
    return _recipes_dir() / f"{safe}.json"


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


def _guide_images_dir(domain: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9.\-]", "_", domain.lower())
    return _recipes_dir() / f"{safe}_guides"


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
    has_guide = bool((r.get("instructions") or "").strip() or (r.get("ai_plan") or "").strip() or (r.get("guide_images") or []))
    if not variants and not has_guide:
        return None
    r["variants"] = variants
    r["steps"] = variants[-1]["steps"] if variants else []
    return r


def save_recipe(domain: str, recipe: dict) -> None:
    _ensure_dirs()
    _domain_file(domain).write_text(
        json.dumps(recipe, ensure_ascii=False, indent=2), encoding="utf-8"
    )


_RECIPE_FIELD_PATTERNS = [
    ("name", r"\b(first\s*name|last\s*name|surname|full\s*name|your\s*name)\b"),
    ("dob", r"\b(date\s*of\s*birth|dob|birthday|birth\s*(?:day|month|year|date))\b"),
    ("gender", r"\b(gender|male|female|sex)\b"),
    ("password", r"\b(password|passcode|new\s*password)\b"),
    ("username", r"\b(username|user\s*name|handle)\b"),
    ("phone", r"\b(phone\s*number|mobile\s*number)\b"),
    ("referral_code", r"\b(referral|invite\s*code|redeem\s*code|promo\s*code)\b"),
    ("id_photo", r"\b(id\s*photo|id\s*card|passport|driver.?s\s*licen[sc]e|identity\s*document|selfie)\b"),
    ("card", r"\b(credit\s*card|debit\s*card|virtual\s*card|cvv|card\s*number)\b"),
]


def infer_recipe_fields(instructions: str, ai_plan: str = "") -> list[str]:
    text = f"{instructions or ''}\n{ai_plan or ''}"
    found = []
    for key, pat in _RECIPE_FIELD_PATTERNS:
        if re.search(pat, text, re.I):
            found.append(key)
    return found


def save_custom_recipe(
    domain: str,
    start_url: str,
    instructions: str,
    *,
    ai_plan: str = "",
    guide_images_bytes: list[bytes] | None = None,
    required_fields: list[str] | None = None,
) -> dict:
    """Save or update a user-written AI recipe (with optional marked reference screenshots)."""
    _ensure_dirs()
    existing = load_recipe(domain) or {"domain": domain}
    gdir = _guide_images_dir(domain)
    saved_imgs = list(existing.get("guide_images") or [])
    if guide_images_bytes:
        gdir.mkdir(parents=True, exist_ok=True)
        for img_b in guide_images_bytes:
            fname = f"shot_{int(time.time() * 1000)}_{len(saved_imgs) + 1}.jpg"
            (gdir / fname).write_bytes(img_b)
            saved_imgs.append(fname)
    now_str = time.strftime("%Y-%m-%d %H:%M")
    variants = _extract_variants(existing)
    req_fields = list(required_fields) if required_fields is not None else (
        existing.get("required_fields") or infer_recipe_fields(instructions, ai_plan)
    )
    record = {
        "domain": domain,
        "start_url": start_url or existing.get("start_url", ""),
        "saved_at": now_str,
        "instructions": (instructions or "").strip(),
        "ai_plan": (ai_plan or existing.get("ai_plan") or "").strip(),
        "required_fields": req_fields,
        "guide_images": saved_imgs[-8:],
        "variants": variants,
        "steps": variants[-1]["steps"] if variants else [],
    }
    save_recipe(domain, record)
    return record


_VOLATILE_SITE_KEYS = frozenset({
    "email", "id_photo", "id_photo_id",
    "card_number", "card_expiry", "card_cvv", "card_zip", "card_country",
})


def save_site_last_details(domain: str, data: dict, notes: list[str] | None = None) -> None:
    dom = (domain or "").strip().lower()
    if not dom:
        return
    clean_data = {
        k: v for k, v in (data or {}).items()
        if k not in _VOLATILE_SITE_KEYS and v not in ("", None)
    }
    clean_notes = [str(n).strip() for n in (notes or []) if str(n).strip()]
    s = load()
    all_sites = dict(s.get("site_last_details") or {})
    all_sites[dom] = {"data": clean_data, "notes": clean_notes}
    s["site_last_details"] = all_sites
    save(s)


def get_site_last_details(domain: str) -> tuple[dict, list[str]]:
    dom = (domain or "").strip().lower()
    if not dom:
        return {}, []
    s = load()
    entry = (s.get("site_last_details") or {}).get(dom) or {}
    return dict(entry.get("data") or {}), list(entry.get("notes") or [])


def recipe_guide_image_paths(domain: str) -> list[str]:
    r = load_recipe(domain)
    if not r:
        return []
    gdir = _guide_images_dir(domain)
    out = []
    for fn in (r.get("guide_images") or []):
        p = gdir / fn
        if p.exists():
            out.append(str(p))
    return out


def add_recipe_variant(domain: str, start_url: str, steps: list[dict], verify_method: str = "") -> tuple[int, bool]:
    """Save a successful step sequence without erasing other working variants or custom guide instructions."""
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
    kept.append({"saved_at": now_str, "steps": steps, "verify_method": verify_method})
    kept = kept[-MAX_RECIPE_VARIANTS:]

    record = {
        "domain": domain,
        "start_url": start_url or existing.get("start_url", ""),
        "saved_at": now_str,
        "instructions": existing.get("instructions", ""),
        "ai_plan": existing.get("ai_plan", ""),
        "required_fields": list(existing.get("required_fields") or []),
        "guide_images": list(existing.get("guide_images") or []),
        "variants": kept,
        "steps": kept[-1]["steps"],
    }
    save_recipe(domain, record)
    return len(kept), is_new


def list_recipes():
    _ensure_dirs()
    out = []
    for f in sorted(_recipes_dir().glob("*.json")):
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
            vs = _extract_variants(r)
            has_inst = bool((r.get("instructions") or "").strip() or (r.get("ai_plan") or "").strip())
            n_imgs = len(r.get("guide_images") or [])
            if not vs and not has_inst and not n_imgs:
                continue
            parts = []
            if has_inst or n_imgs:
                gtxt = "AI guide" + (f" ({n_imgs} img)" if n_imgs else "")
                parts.append(gtxt)
            if vs:
                counts = [len(v["steps"]) for v in vs]
                step_txt = f"{min(counts)}–{max(counts)} steps" if min(counts) != max(counts) else f"{counts[0]} steps"
                flow_txt = f"{len(vs)} flow" + ("s" if len(vs) != 1 else "")
                parts.append(f"{flow_txt}, {step_txt}")
            out.append((r.get("domain", f.stem), " + ".join(parts)))
        except json.JSONDecodeError:
            continue
    return out


def _fmt_step_line(idx: int, st: dict) -> str:
    act = str(st.get("action") or "").strip().lower()
    desc = str(st.get("desc") or "").strip()
    val = str(st.get("value") or "").strip()
    loc = st.get("locator") or {}
    target = loc.get("text") or loc.get("css") or loc.get("tag") or ""
    if desc:
        if val and val not in desc and act in ("type", "select", "goto", "upload"):
            return f"Step {idx}: {desc} ({act}: {val})"
        return f"Step {idx}: {desc}"
    if act == "click":
        return f"Step {idx}: Click {target}"
    if act == "type":
        return f"Step {idx}: Type {val} into {target}"
    if act == "select":
        return f"Step {idx}: Select {val} in {target}"
    if act == "upload":
        return f"Step {idx}: Upload {val or '{{id_photo}}'} to {target}"
    if act == "ask":
        return f"Step {idx}: Ask user for {st.get('key') or val or 'input'}"
    if act == "wait":
        return f"Step {idx}: Wait {st.get('seconds') or 3}s"
    if act == "goto":
        return f"Step {idx}: Open {val}"
    return f"Step {idx}: {act} {val or target}".strip()


def format_recipe_export(domain: str) -> str:
    """Format a complete, copy-pasteable recipe (URL + instructions + AI plan + all auto-updated recorded flows)."""
    rec = load_recipe(domain)
    if not rec:
        return ""
    url = (rec.get("start_url") or f"https://{domain}").strip()
    lines = [f"Site: {url}"]
    req = list(rec.get("required_fields") or [])
    if req:
        lines.append("Required Info: " + ", ".join(req))

    ai_plan = (rec.get("ai_plan") or "").strip()
    inst = (rec.get("instructions") or "").strip()
    if ai_plan:
        lines.append("")
        lines.append("Recipe Steps (AI Plan):")
        lines.append(ai_plan)
    elif inst:
        lines.append("")
        lines.append("Recipe Instructions:")
        lines.append(inst)

    if inst and ai_plan and inst != ai_plan:
        lines.append("")
        lines.append("Original Notes:")
        lines.append(inst[:800])

    variants = _extract_variants(rec)
    if variants:
        lines.append("")
        lines.append(f"Auto-Updated Working Flows ({len(variants)} saved):")
        for v_idx, v in enumerate(variants, 1):
            vm = v.get("verify_method") or "any"
            saved_at = v.get("saved_at") or ""
            hdr = f"--- Flow #{v_idx} (mode: {vm}" + (f", updated: {saved_at}" if saved_at else "") + ") ---"
            lines.append(hdr)
            for s_idx, st in enumerate(v.get("steps") or [], 1):
                lines.append(_fmt_step_line(s_idx, st))

    return "\n".join(lines)


def get_active_recipe() -> dict | None:
    dom = (get("active_recipe") or "").strip()
    if not dom:
        return None
    rec = load_recipe(dom)
    if not rec:
        set("active_recipe", "")
        return None
    return rec


def delete_recipe(domain: str) -> bool:
    f = _domain_file(domain)
    gdir = _guide_images_dir(domain)
    deleted = False
    if f.exists():
        f.unlink()
        deleted = True
    if gdir.exists():
        shutil.rmtree(gdir, ignore_errors=True)
        deleted = True
    if (get("active_recipe") or "").strip().lower() == domain.lower():
        set("active_recipe", "")
    return deleted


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
        if _accounts_file().exists():
            try:
                items = json.loads(_accounts_file().read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                items = []
        items.append(record)
        _accounts_file().write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def list_accounts() -> list[dict]:
    if not _accounts_file().exists():
        return []
    try:
        return json.loads(_accounts_file().read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []


def clear_accounts() -> int:
    items = list_accounts()
    cnt = len(items)
    _ensure_dirs()
    with _lock:
        _accounts_file().write_text("[]", encoding="utf-8")
    return cnt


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

# ---------------------------------------------------------------- saved ID photos & 5-day cooldown

ID_PHOTO_COOLDOWN_SECONDS = 5 * 24 * 3600   # 5 days (ready again on day 6)


def _photo_id(entry_or_id) -> str:
    if isinstance(entry_or_id, dict):
        return str(entry_or_id.get("id") or "").strip()
    return str(entry_or_id or "").strip()


def id_photo_path(entry_or_id, data: dict | None = None) -> str | None:
    """Return full filesystem path for an ID photo entry or photo_id, if it exists."""
    if isinstance(entry_or_id, dict):
        fname = entry_or_id.get("file") or ""
        if fname:
            fp = _id_photos_dir() / fname
            if fp.exists() and fp.stat().st_size > 0:
                return str(fp)
    pid = _photo_id(entry_or_id)
    if not pid:
        return None
    data = load() if data is None else data
    for item in (data.get("id_photos") or []):
        if isinstance(item, dict) and _photo_id(item) == pid:
            fp = _id_photos_dir() / str(item.get("file") or "")
            if fp.exists() and fp.stat().st_size > 0:
                return str(fp)
    return None


def list_id_photos(data: dict | None = None) -> list[dict]:
    """Return all saved ID photos whose files exist on disk (auto-migrating legacy id_photo.jpg)."""
    _ensure_dirs()
    own_load = data is None
    data = load() if own_load else data
    photos = []
    for item in (data.get("id_photos") or []):
        if not isinstance(item, dict) or not item.get("id") or not item.get("file"):
            continue
        fp = _id_photos_dir() / str(item["file"])
        if fp.exists() and fp.stat().st_size > 0:
            photos.append(dict(item))
    # Auto-migrate single legacy data/id_photo.jpg into the backup pool
    if not photos and _legacy_id_photo_file().exists() and _legacy_id_photo_file().stat().st_size > 0:
        pid = f"p{int(time.time() * 1000)}"
        fname = f"{pid}.jpg"
        dst = _id_photos_dir() / fname
        dst.write_bytes(_legacy_id_photo_file().read_bytes())
        entry = {"id": pid, "file": fname, "added_at": time.strftime("%Y-%m-%d %H:%M")}
        photos = [entry]
        if own_load:
            data["id_photos"] = photos
            data["active_id_photo"] = pid
            save(data)
    return photos


def add_id_photo(photo_bytes: bytes) -> tuple[dict, int]:
    """Save a new ID photo to the backup pool. Returns (entry, total_count)."""
    _ensure_dirs()
    data = load()
    photos = list_id_photos(data)
    pid = f"p{int(time.time() * 1000)}_{len(photos) + 1}"
    fname = f"{pid}.jpg"
    dst = _id_photos_dir() / fname
    with _lock:
        tmp = dst.with_suffix(".tmp")
        tmp.write_bytes(photo_bytes)
        tmp.replace(dst)
    entry = {"id": pid, "file": fname, "added_at": time.strftime("%Y-%m-%d %H:%M")}
    photos.append(entry)
    data["id_photos"] = photos
    if not data.get("active_id_photo"):
        data["active_id_photo"] = pid
    save(data)
    return entry, len(photos)


def save_id_photo(photo_bytes: bytes) -> str:
    """Backward-compatible helper: adds photo to pool and returns its path."""
    entry, _ = add_id_photo(photo_bytes)
    return str(_id_photos_dir() / entry["file"])


def remove_id_photo(index: int) -> bool:
    """Remove an ID photo by 0-based index, delete its file, and clean up its cooldown."""
    data = load()
    photos = list_id_photos(data)
    if index < 0 or index >= len(photos):
        return False
    removed = photos.pop(index)
    pid = _photo_id(removed)
    fp = _id_photos_dir() / str(removed.get("file") or "")
    try:
        if fp.exists():
            fp.unlink()
    except OSError:
        pass
    data["id_photos"] = photos
    cds = dict(data.get("id_photo_cooldowns") or {})
    cds.pop(pid, None)
    data["id_photo_cooldowns"] = cds
    if data.get("active_id_photo") == pid:
        nxt = get_available_id_photo(data=data)
        data["active_id_photo"] = nxt["id"] if nxt else (photos[0]["id"] if photos else "")
    save(data)
    return True


def id_photo_cooldown_remaining(entry_or_id, data: dict | None = None, now: float | None = None) -> int:
    """Seconds remaining in 5-day cooldown for an ID photo, or 0 if ready."""
    pid = _photo_id(entry_or_id)
    if not pid:
        return 0
    data = load() if data is None else data
    until = (data.get("id_photo_cooldowns") or {}).get(pid)
    if not until:
        return 0
    rem = int(until - (time.time() if now is None else now))
    return rem if rem > 0 else 0


def set_id_photo_cooldown(entry_or_id, seconds: int = ID_PHOTO_COOLDOWN_SECONDS) -> None:
    """Put an ID photo on 5-day cooldown while keeping it saved in the backup pool."""
    pid = _photo_id(entry_or_id)
    if not pid or seconds <= 0:
        return
    now = time.time()
    data = load()
    photos = list_id_photos(data)
    valid_ids = {_photo_id(x) for x in photos}
    cds = {k: ts for k, ts in (data.get("id_photo_cooldowns") or {}).items()
           if ts > now and k in valid_ids}
    if pid in valid_ids:
        cds[pid] = now + seconds
    data["id_photo_cooldowns"] = cds
    save(data)


def clear_id_photo_cooldown(entry_or_id) -> None:
    """Remove cooldown from a specific ID photo."""
    pid = _photo_id(entry_or_id)
    if not pid:
        return
    data = load()
    cds = dict(data.get("id_photo_cooldowns") or {})
    if pid in cds:
        cds.pop(pid, None)
        data["id_photo_cooldowns"] = cds
        save(data)


def clear_all_id_photo_cooldowns() -> int:
    """Clear cooldowns from all saved ID photos. Returns how many were cleared."""
    data = load()
    cds = data.get("id_photo_cooldowns") or {}
    count = len(cds)
    if count:
        data["id_photo_cooldowns"] = {}
        save(data)
    return count


def get_available_id_photo(exclude_ids=None, data: dict | None = None) -> dict | None:
    """Return the first saved ID photo not on cooldown (preferring active_id_photo if ready)."""
    data = load() if data is None else data
    photos = list_id_photos(data)
    if not photos:
        return None
    excl = {_photo_id(x) for x in (exclude_ids or ())}
    now = time.time()
    active_id = str(data.get("active_id_photo") or "")
    ordered = sorted(photos, key=lambda x: 0 if _photo_id(x) == active_id else 1)
    for item in ordered:
        pid = _photo_id(item)
        if pid in excl:
            continue
        if id_photo_cooldown_remaining(pid, data, now) == 0:
            return dict(item)
    return None


def next_backup_id_photo(failed_id: str, cooldown_seconds: int = ID_PHOTO_COOLDOWN_SECONDS,
                         exclude_ids=None) -> dict | None:
    """Put failed_id on 5-day cooldown (keeping it saved) and return the next ready backup ID photo."""
    fid = _photo_id(failed_id)
    if fid:
        set_id_photo_cooldown(fid, cooldown_seconds)
    excl = {_photo_id(x) for x in (exclude_ids or ())}
    if fid:
        excl.add(fid)
    nxt = get_available_id_photo(exclude_ids=excl)
    if nxt:
        set("active_id_photo", nxt["id"])
    return nxt


def get_id_photo_path() -> str | None:
    """Return path of the next ready (non-cooldown) ID photo, or None."""
    avail = get_available_id_photo()
    return id_photo_path(avail) if avail else None


def has_id_photo() -> bool:
    return bool(list_id_photos())


def delete_id_photo() -> bool:
    """Delete legacy single ID photo if present."""
    with _lock:
        if _legacy_id_photo_file().exists():
            _legacy_id_photo_file().unlink()
            return True
    return False


# ---------------------------------------------------------------- backup cards & 10-day cooldown

CARD_COOLDOWN_SECONDS = 10 * 24 * 3600   # 10 days


def card_key(card_or_num) -> str:
    """Normalized digits-only identifier for a credit card."""
    raw = card_or_num.get("card_number", "") if isinstance(card_or_num, dict) else str(card_or_num or "")
    return re.sub(r"\D", "", str(raw))


def _norm_card(card: dict) -> dict:
    num = card_key(card)
    out = {}
    if num:
        out["card_number"] = num
    for k in ("card_expiry", "card_cvv", "zip_code"):
        v = str(card.get(k) or "").strip()
        if v:
            out[k] = v
    return out


def list_cards(data: dict | None = None) -> list[dict]:
    """Return all saved cards (auto-including legacy last_card if cards list is empty)."""
    data = load() if data is None else data
    cards = [c for c in (data.get("cards") or []) if isinstance(c, dict) and card_key(c)]
    if not cards:
        last = data.get("last_card") or {}
        if isinstance(last, dict) and card_key(last):
            cards = [_norm_card(last)]
    return cards


def add_card(card: dict) -> tuple[bool, int]:
    """Add or update a card in the saved cards list. Returns (is_new, total_cards)."""
    norm = _norm_card(card)
    k = card_key(norm)
    if not k:
        return False, len(list_cards())
    data = load()
    cards = list_cards(data)
    is_new = True
    for idx, existing in enumerate(cards):
        if card_key(existing) == k:
            cards[idx] = {**existing, **norm}
            is_new = False
            break
    if is_new:
        cards.append(norm)
    data["cards"] = cards
    if not card_key(data.get("last_card") or {}) or card_key(data.get("last_card") or {}) == k:
        data["last_card"] = norm
    save(data)
    return is_new, len(cards)


def remove_card(index: int) -> bool:
    """Remove a card by 0-based index from saved cards and clean up its cooldown."""
    data = load()
    cards = list_cards(data)
    if index < 0 or index >= len(cards):
        return False
    removed = cards.pop(index)
    rk = card_key(removed)
    data["cards"] = cards
    cds = dict(data.get("card_cooldowns") or {})
    cds.pop(rk, None)
    data["card_cooldowns"] = cds
    if card_key(data.get("last_card") or {}) == rk:
        nxt = get_available_card(data=data)
        data["last_card"] = nxt if nxt else (cards[0] if cards else {})
    save(data)
    return True


def card_cooldown_remaining(card_or_num, data: dict | None = None, now: float | None = None) -> int:
    """Seconds remaining in 10-day cooldown for a card, or 0 if ready."""
    k = card_key(card_or_num)
    if not k:
        return 0
    data = load() if data is None else data
    until = (data.get("card_cooldowns") or {}).get(k)
    if not until:
        return 0
    rem = int(until - (time.time() if now is None else now))
    return rem if rem > 0 else 0


def set_card_cooldown(card_or_num, seconds: int = CARD_COOLDOWN_SECONDS) -> None:
    """Put a card on cooldown (default 10 days) while keeping it saved in the card pool."""
    k = card_key(card_or_num)
    if not k or seconds <= 0:
        return
    now = time.time()
    data = load()
    cards = list_cards(data)
    # Keep failed card saved in cards list so it stays as a backup after cooldown expires
    if isinstance(card_or_num, dict) and not any(card_key(c) == k for c in cards):
        cards.append(_norm_card(card_or_num))
    data["cards"] = cards
    valid_keys = {card_key(c) for c in cards}
    cds = {ck: ts for ck, ts in (data.get("card_cooldowns") or {}).items()
           if ts > now and ck in valid_keys}
    cds[k] = now + seconds
    data["card_cooldowns"] = cds
    save(data)


def clear_card_cooldown(card_or_num) -> None:
    """Remove cooldown from a card."""
    k = card_key(card_or_num)
    if not k:
        return
    data = load()
    cds = dict(data.get("card_cooldowns") or {})
    if k in cds:
        cds.pop(k, None)
        data["card_cooldowns"] = cds
        save(data)


def clear_all_card_cooldowns() -> int:
    """Clear cooldowns from all saved cards. Returns how many were cleared."""
    data = load()
    cds = data.get("card_cooldowns") or {}
    count = len(cds)
    if count:
        data["card_cooldowns"] = {}
        save(data)
    return count


def get_available_card(exclude_keys=None, data: dict | None = None) -> dict | None:
    """Return the first saved card not on cooldown (preferring last_card if it is ready)."""
    data = load() if data is None else data
    cards = list_cards(data)
    if not cards:
        return None
    excl = {card_key(x) for x in (exclude_keys or ())}
    now = time.time()
    last_k = card_key(data.get("last_card") or {})
    # Prefer the currently selected/last card if it's ready and not excluded
    ordered = sorted(cards, key=lambda c: 0 if card_key(c) == last_k else 1)
    for c in ordered:
        ck = card_key(c)
        if ck in excl:
            continue
        if card_cooldown_remaining(ck, data, now) == 0:
            return dict(c)
    return None


def next_backup_card(failed_card: dict, cooldown_seconds: int = CARD_COOLDOWN_SECONDS,
                     exclude_keys=None) -> dict | None:
    """Put failed_card on 10-day cooldown (keeping it saved) and return the next ready backup card."""
    fk = card_key(failed_card)
    if fk:
        set_card_cooldown(failed_card, cooldown_seconds)
    excl = {card_key(x) for x in (exclude_keys or ())}
    if fk:
        excl.add(fk)
    nxt = get_available_card(exclude_keys=excl)
    if nxt:
        set("last_card", nxt)
    return nxt

# ---------------------------------------------------------------- backup emails pool

_EMAIL_EXTRACT_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def extract_emails(text: str) -> list[str]:
    """Extract unique email addresses from plain text or file content, preserving order."""
    seen = {}
    out: list[str] = []
    for raw in _EMAIL_EXTRACT_RE.findall(str(text or "")):
        e = raw.strip()
        low = e.lower()
        if low not in seen:
            seen[low] = True
            out.append(e)
    return out


def load_emails() -> list[dict]:
    _ensure_dirs()
    with _lock:
        if _emails_file().exists():
            try:
                raw = json.loads(_emails_file().read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    return [x for x in raw if isinstance(x, dict) and x.get("email")]
            except json.JSONDecodeError:
                pass
    return []


def save_emails(items: list[dict]) -> None:
    _ensure_dirs()
    with _lock:
        tmp = _emails_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_emails_file())


def add_emails(emails: list[str]) -> tuple[int, int]:
    """Add new unique emails to the backup pool. Returns (added_count, unused_count)."""
    items = load_emails()
    existing = {str(x["email"]).strip().lower() for x in items}
    added = 0
    now_str = time.strftime("%Y-%m-%d %H:%M")
    for raw in emails:
        e = str(raw or "").strip()
        low = e.lower()
        if not e or low in existing:
            continue
        existing.add(low)
        items.append({"email": e, "status": "unused", "result": "", "added_at": now_str, "used_at": ""})
        added += 1
    if added:
        save_emails(items)
    unused = sum(1 for x in items if x.get("status") == "unused")
    return added, unused


def remove_emails(emails: list[str]) -> tuple[int, int]:
    """Remove matching emails from the backup pool. Returns (removed_count, unused_count)."""
    targets = {str(e or "").strip().lower() for e in emails if str(e or "").strip()}
    if not targets:
        items = load_emails()
        return 0, sum(1 for x in items if x.get("status") == "unused")
    items = load_emails()
    kept = [x for x in items if str(x["email"]).strip().lower() not in targets]
    removed = len(items) - len(kept)
    if removed:
        save_emails(kept)
    unused = sum(1 for x in kept if x.get("status") == "unused")
    return removed, unused


def clear_unused_emails() -> int:
    """Delete all unused emails from the pool (keeping used history for export)."""
    items = load_emails()
    kept = [x for x in items if x.get("status") != "unused"]
    removed = len(items) - len(kept)
    if removed:
        save_emails(kept)
    return removed


def email_stats() -> dict:
    items = load_emails()
    unused = sum(1 for x in items if x.get("status") == "unused")
    completed = sum(1 for x in items if x.get("status") == "used" and x.get("result") == "completed")
    incomplete = sum(1 for x in items if x.get("status") == "used" and x.get("result") == "incomplete")
    in_progress = sum(1 for x in items if x.get("status") == "used" and x.get("result") == "in_progress")
    return {
        "total": len(items),
        "unused": unused,
        "used": len(items) - unused,
        "completed": completed,
        "incomplete": incomplete,
        "in_progress": in_progress,
    }


def upcoming_emails(limit: int = 3, current_email: str | None = None) -> list[tuple[str, str]]:
    """Return up to `limit` emails showing current/next queue (never dumping the full list)."""
    items = load_emails()
    out: list[tuple[str, str]] = []
    cur_low = (current_email or "").strip().lower()
    if cur_low:
        out.append((current_email.strip(), "🔄 Using now"))
    for x in items:
        if len(out) >= limit:
            break
        if x.get("status") != "unused":
            continue
        em = str(x["email"]).strip()
        if em.lower() == cur_low:
            continue
        badge = "▶️ Next" if len(out) == 0 else "⏭ Upcoming"
        out.append((em, badge))
    return out


def pop_next_email() -> tuple[str | None, int]:
    """Claim the next unused email (marked used immediately so it is never reused).

    Returns (email_or_None, remaining_unused_count).
    """
    items = load_emails()
    chosen = None
    for x in items:
        if x.get("status") == "unused":
            x["status"] = "used"
            x["result"] = "in_progress"
            x["used_at"] = time.strftime("%Y-%m-%d %H:%M")
            chosen = str(x["email"]).strip()
            break
    if chosen is not None:
        save_emails(items)
    rem = sum(1 for x in items if x.get("status") == "unused")
    return chosen, rem


def mark_email_result(email: str, completed: bool) -> None:
    """Update a used pool email's final result to 'completed' or 'incomplete'."""
    target = str(email or "").strip().lower()
    if not target:
        return
    items = load_emails()
    changed = False
    for x in items:
        if str(x["email"]).strip().lower() == target:
            x["status"] = "used"
            x["result"] = "completed" if completed else "incomplete"
            if not x.get("used_at"):
                x["used_at"] = time.strftime("%Y-%m-%d %H:%M")
            changed = True
            break
    if changed:
        save_emails(items)


def format_emails_export() -> str:
    """Format all pool emails for .txt download with | Used | Completed / Incomplete markers."""
    items = load_emails()
    lines = []
    for x in items:
        em = str(x["email"]).strip()
        if x.get("status") != "used":
            lines.append(em)
        else:
            res = x.get("result") or ""
            if res == "completed":
                lines.append(f"{em} | Used | Completed")
            elif res == "incomplete":
                lines.append(f"{em} | Used | Incomplete")
            else:
                lines.append(f"{em} | Used | In Progress")
    return "\n".join(lines) + ("\n" if lines else "")


def factory_reset() -> None:
    """Wipe everything inside data/ (settings, API key, cards, ID photos, emails, proxies, recipes, accounts, screenshots)
    and recreate clean empty directories with default settings."""
    with _lock:
        if DATA_DIR.exists():
            shutil.rmtree(DATA_DIR, ignore_errors=True)
        _ensure_dirs()
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(DEFAULTS), indent=2), encoding="utf-8")
        tmp.replace(SETTINGS_FILE)


# ---------------------------------------------------------------- user access control

def _user_entry(name: str, username: str, ts_key: str) -> dict:
    return {
        "name": (name or "Unknown").strip()[:80] or "Unknown",
        "username": (username or "").lstrip("@").strip()[:64],
        ts_key: time.strftime("%Y-%m-%d %H:%M"),
    }


def is_user_approved(uid: int) -> bool:
    s = load()
    key = str(uid)
    return key in (s.get("approved_users") or {}) and key not in (s.get("blocked_users") or {})


def is_user_blocked(uid: int) -> bool:
    s = load()
    return str(uid) in (s.get("blocked_users") or {})


def add_pending_user(uid: int, name: str, username: str) -> bool:
    """Record a new access request. Returns True if newly added, False if already pending."""
    key = str(uid)
    data = load()
    pending = dict(data.get("pending_users") or {})
    if key in pending:
        pending[key]["name"] = (name or pending[key].get("name") or "Unknown").strip()[:80]
        pending[key]["username"] = (username or "").lstrip("@").strip()[:64]
        data["pending_users"] = pending
        save(data)
        return False
    pending[key] = _user_entry(name, username, "requested_at")
    data["pending_users"] = pending
    save(data)
    return True


def approve_user(uid: int, name: str = "", username: str = "") -> dict:
    key = str(uid)
    data = load()
    pending = dict(data.get("pending_users") or {})
    approved = dict(data.get("approved_users") or {})
    blocked = dict(data.get("blocked_users") or {})
    prev = pending.pop(key, None) or blocked.pop(key, None) or approved.get(key) or {}
    entry = _user_entry(name or prev.get("name", ""), username or prev.get("username", ""), "approved_at")
    approved[key] = entry
    data["pending_users"] = pending
    data["approved_users"] = approved
    data["blocked_users"] = blocked
    save(data)
    return entry


def decline_user(uid: int) -> dict | None:
    key = str(uid)
    data = load()
    pending = dict(data.get("pending_users") or {})
    removed = pending.pop(key, None)
    data["pending_users"] = pending
    save(data)
    return removed


def block_user(uid: int) -> dict | None:
    key = str(uid)
    data = load()
    pending = dict(data.get("pending_users") or {})
    approved = dict(data.get("approved_users") or {})
    blocked = dict(data.get("blocked_users") or {})
    prev = approved.pop(key, None) or pending.pop(key, None) or blocked.get(key)
    if not prev:
        return None
    entry = _user_entry(prev.get("name", ""), prev.get("username", ""), "blocked_at")
    blocked[key] = entry
    data["pending_users"] = pending
    data["approved_users"] = approved
    data["blocked_users"] = blocked
    save(data)
    return entry


def unblock_user(uid: int) -> dict | None:
    key = str(uid)
    data = load()
    blocked = dict(data.get("blocked_users") or {})
    approved = dict(data.get("approved_users") or {})
    prev = blocked.pop(key, None)
    if not prev:
        return None
    entry = _user_entry(prev.get("name", ""), prev.get("username", ""), "approved_at")
    approved[key] = entry
    data["blocked_users"] = blocked
    data["approved_users"] = approved
    save(data)
    return entry


def remove_blocked_user(uid: int) -> dict | None:
    key = str(uid)
    data = load()
    blocked = dict(data.get("blocked_users") or {})
    removed = blocked.pop(key, None)
    data["blocked_users"] = blocked
    save(data)
    return removed


def get_access_lists() -> tuple[dict, dict, dict]:
    s = load()
    return (
        dict(s.get("pending_users") or {}),
        dict(s.get("approved_users") or {}),
        dict(s.get("blocked_users") or {}),
    )
