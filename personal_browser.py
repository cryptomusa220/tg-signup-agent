"""Dedicated persistent Personal Browser module (100% isolated from signup bot).

- Keeps a single persistent Chromium profile in data/personal_browser/profile/
  so multiple Gmail accounts & cookies stay logged in across restarts.
- Has its own Gemini API key, main/backup models, and custom AI recipes
  in data/personal_browser/pb_settings.json and data/personal_browser/pb_recipes/.
- NEVER auto-cancels a task: on errors, login prompts, or completion, it sends
  a screenshot and asks the Boss what to do next until explicitly finished or stopped.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import shutil
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from playwright.async_api import BrowserContext, Page, Playwright

import browser as br
import gemini
import store

PB_DIR = store.DATA_DIR / "personal_browser"
PB_PROFILE_DIR = PB_DIR / "profile"
PB_SETTINGS_FILE = PB_DIR / "pb_settings.json"
PB_RECIPES_DIR = PB_DIR / "pb_recipes"
PB_BRAIN_FILE = PB_DIR / "pb_brain.json"

PB_DEFAULTS = {
    "gemini_api_key": "",
    "main_model": "",
    "backup_model": "",
    "active_recipe": "",
    "last_url": "https://mail.google.com/",
    "cdp_url": "",
}

_pb_lock = threading.Lock()
_ctx_lock = asyncio.Lock()
_active_cdp_browser = None
_active_ctx: BrowserContext | None = None
_active_page: Page | None = None
_cdp_session = None
_live_server: asyncio.AbstractServer | None = None
_live_port: int = 0
_live_status: str = 'Idle'
_last_frame: bytes = b''
_last_frame_ts: float = 0.0
_frame_lock = asyncio.Lock()


# ---------------------------------------------------------------- storage

def _ensure_pb_dirs() -> None:
    for d in (PB_DIR, PB_PROFILE_DIR, PB_RECIPES_DIR):
        d.mkdir(parents=True, exist_ok=True)


def pb_load() -> dict:
    _ensure_pb_dirs()
    with _pb_lock:
        if PB_SETTINGS_FILE.exists():
            try:
                data = json.loads(PB_SETTINGS_FILE.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
            except json.JSONDecodeError:
                data = {}
        else:
            data = {}
    merged = dict(PB_DEFAULTS)
    merged.update(data)
    return merged


def pb_save(data: dict) -> None:
    _ensure_pb_dirs()
    with _pb_lock:
        tmp = PB_SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(PB_SETTINGS_FILE)


def pb_get(key: str):
    return pb_load().get(key, PB_DEFAULTS.get(key))


def pb_set(key: str, value) -> None:
    d = pb_load()
    d[key] = value
    pb_save(d)


def effective_ai_config() -> tuple[str, str, str]:
    """Return (api_key, main_model, backup_model), falling back to main bot settings if unset."""
    ps = pb_load()
    ms = store.load()
    key = (ps.get("gemini_api_key") or "").strip() or (ms.get("gemini_api_key") or "").strip()
    main_m = (ps.get("main_model") or "").strip() or (ms.get("main_model") or "").strip()
    back_m = (ps.get("backup_model") or "").strip() or (ms.get("backup_model") or "").strip()
    return key, main_m, back_m




# ---------------------------------------------------------------- self-learning AI Brain

def pb_brain_load() -> list[dict]:
    _ensure_pb_dirs()
    with _pb_lock:
        if not PB_BRAIN_FILE.exists():
            return []
        try:
            data = json.loads(PB_BRAIN_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            return []


def pb_brain_save(lessons: list[dict]) -> None:
    _ensure_pb_dirs()
    with _pb_lock:
        tmp = PB_BRAIN_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(lessons[-50:], ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(PB_BRAIN_FILE)


def pb_brain_add(rule: str, site: str = "", source: str = "boss") -> list[dict]:
    rule = (rule or "").strip()
    if not rule:
        return pb_brain_load()
    lessons = pb_brain_load()
    low = rule.lower()
    if not any((x.get("rule") or "").strip().lower() == low for x in lessons):
        lessons.append({
            "rule": rule[:260],
            "site": (site or "").strip()[:80],
            "source": source,
            "saved_at": time.strftime("%Y-%m-%d %H:%M"),
        })
        pb_brain_save(lessons)
    return lessons


def pb_brain_clear() -> None:
    pb_brain_save([])


def pb_brain_prompt_block() -> str:
    lessons = pb_brain_load()
    if not lessons:
        return ""
    lines = ["LEARNED BRAIN MEMORY (APPLY THESE PERMANENT LESSONS FROM PAST TASKS & BOSS CORRECTIONS):"]
    for i, item in enumerate(lessons[-25:], 1):
        site_tag = f"[{item['site']}] " if item.get("site") else ""
        lines.append(f"{i}. {site_tag}{item.get('rule', '')}")
    return "\n".join(lines)


async def pb_brain_reflect(
    goal: str,
    corrections: list[str],
    history: list[str],
    site: str = "",
) -> list[str]:
    """Use Gemini to synthesize reusable lessons from live Boss corrections & completed runs."""
    if not corrections and len(history) < 3:
        return []
    api_key, main_m, back_m = effective_ai_config()
    if not api_key or not main_m:
        return []
    sys_p = (
        "You are updating a personal browser automation agent's long-term Brain memory.\n"
        "Analyze the user's goal, any live corrections the Boss gave during the run, and the actions that succeeded.\n"
        "Extract 1 to 3 short, reusable, general rules so the agent avoids the same mistake in future runs.\n"
        "NEVER include passwords, OTP codes, or private email addresses in the rules.\n"
        "Return ONLY valid JSON: {\"lessons\": [\"short actionable rule 1\", ...]}"
    )
    user_txt = (
        f"SITE: {site}\n"
        f"GOAL: {goal[:400]}\n\n"
        f"LIVE BOSS CORRECTIONS:\n" + ("\n".join(f"- {c}" for c in corrections) or "(none)") + "\n\n"
        f"RECENT ACTION HISTORY:\n" + "\n".join(history[-15:])
    )
    try:
        res = await gemini.generate_json(api_key, main_m, sys_p, [gemini.text_part(user_txt)])
    except Exception:  # noqa: BLE001
        if back_m and back_m != main_m:
            try:
                res = await gemini.generate_json(api_key, back_m, sys_p, [gemini.text_part(user_txt)])
            except Exception:  # noqa: BLE001
                return []
        else:
            return []
    raw = res.get("lessons") if isinstance(res, dict) else []
    added: list[str] = []
    if isinstance(raw, list):
        for r in raw[:3]:
            s = str(r).strip()
            if s:
                pb_brain_add(s, site=site, source="ai_reflection")
                added.append(s)
    return added

# ---------------------------------------------------------------- personal recipes

def _slug(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9.\-_]+", "_", (name or "recipe").strip().lower()).strip("_")
    return s[:60] or "recipe"


def _pb_recipe_file(name: str) -> Path:
    return PB_RECIPES_DIR / f"{_slug(name)}.json"


def _pb_guide_dir(name: str) -> Path:
    return PB_RECIPES_DIR / f"{_slug(name)}_guides"


def pb_load_recipe(name: str) -> dict | None:
    _ensure_pb_dirs()
    f = _pb_recipe_file(name)
    if not f.exists():
        return None
    try:
        r = json.loads(f.read_text(encoding="utf-8"))
        return r if isinstance(r, dict) else None
    except json.JSONDecodeError:
        return None


def pb_save_recipe(
    name: str,
    start_url: str,
    instructions: str,
    *,
    ai_plan: str = "",
    guide_images_bytes: list[bytes] | None = None,
    recorded_steps: list[dict] | None = None,
) -> dict:
    _ensure_pb_dirs()
    existing = pb_load_recipe(name) or {"name": name}
    gdir = _pb_guide_dir(name)
    saved_imgs = list(existing.get("guide_images") or [])
    if guide_images_bytes:
        gdir.mkdir(parents=True, exist_ok=True)
        for img_b in guide_images_bytes:
            fn = f"shot_{int(time.time() * 1000)}_{len(saved_imgs) + 1}.jpg"
            (gdir / fn).write_bytes(img_b)
            saved_imgs.append(fn)
    flows = list(existing.get("flows") or [])
    if recorded_steps:
        flows.append({"saved_at": time.strftime("%Y-%m-%d %H:%M"), "steps": recorded_steps})
        flows = flows[-6:]
    rec = {
        "name": existing.get("name") or name,
        "slug": _slug(name),
        "start_url": (start_url or existing.get("start_url") or "").strip(),
        "instructions": (instructions or existing.get("instructions") or "").strip(),
        "ai_plan": (ai_plan or existing.get("ai_plan") or "").strip(),
        "guide_images": saved_imgs[-8:],
        "flows": flows,
        "saved_at": time.strftime("%Y-%m-%d %H:%M"),
    }
    _pb_recipe_file(name).write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    return rec


def pb_recipe_image_paths(name: str) -> list[str]:
    rec = pb_load_recipe(name)
    if not rec:
        return []
    gdir = _pb_guide_dir(name)
    out = []
    for fn in (rec.get("guide_images") or []):
        p = gdir / fn
        if p.exists():
            out.append(str(p))
    return out


def pb_list_recipes() -> list[tuple[str, str]]:
    _ensure_pb_dirs()
    out = []
    for f in sorted(PB_RECIPES_DIR.glob("*.json")):
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
            name = r.get("name") or f.stem
            parts = []
            if (r.get("instructions") or "").strip() or (r.get("ai_plan") or "").strip():
                n_img = len(r.get("guide_images") or [])
                parts.append("AI guide" + (f" ({n_img} img)" if n_img else ""))
            flows = r.get("flows") or []
            if flows:
                parts.append(f"{len(flows)} flow{'s' if len(flows) != 1 else ''}")
            out.append((name, " + ".join(parts) or "saved"))
        except json.JSONDecodeError:
            continue
    return out


def pb_get_active_recipe() -> dict | None:
    name = (pb_get("active_recipe") or "").strip()
    if not name:
        return None
    rec = pb_load_recipe(name)
    if not rec:
        pb_set("active_recipe", "")
        return None
    return rec


def pb_delete_recipe(name: str) -> bool:
    f = _pb_recipe_file(name)
    gdir = _pb_guide_dir(name)
    deleted = False
    if f.exists():
        f.unlink()
        deleted = True
    if gdir.exists():
        shutil.rmtree(gdir, ignore_errors=True)
        deleted = True
    if (pb_get("active_recipe") or "").strip().lower() == name.strip().lower():
        pb_set("active_recipe", "")
    return deleted


def pb_format_recipe_export(name: str) -> str:
    rec = pb_load_recipe(name)
    if not rec:
        return ""
    lines = [f"Recipe: {rec.get('name') or name}"]
    if rec.get("start_url"):
        lines.append(f"Site: {rec['start_url']}")
    if rec.get("ai_plan"):
        lines += ["", "AI Plan:", rec["ai_plan"]]
    elif rec.get("instructions"):
        lines += ["", "Instructions:", rec["instructions"]]
    flows = rec.get("flows") or []
    if flows:
        lines += ["", f"Recorded Working Flows ({len(flows)}):"]
        for fi, fl in enumerate(flows, 1):
            lines.append(f"--- Flow #{fi} ({fl.get('saved_at', '')}) ---")
            for si, st in enumerate(fl.get("steps") or [], 1):
                desc = st.get("desc") or f"{st.get('action', '')} {st.get('value', '')}".strip()
                lines.append(f"Step {si}: {desc}")
    return "\n".join(lines)


# ---------------------------------------------------------------- persistent browser lifecycle

async def ensure_page(pw: Playwright, headless: bool = True) -> Page:
    """Open (or reuse) the single persistent Chrome/Chromium profile (or connect to Real Chrome CDP)."""
    global _active_cdp_browser, _active_ctx, _active_page, _cdp_session
    _ensure_pb_dirs()
    async with _ctx_lock:
        if _active_ctx is not None:
            try:
                pages = _active_ctx.pages
                if _active_page and not _active_page.is_closed():
                    return _active_page
                if pages:
                    _active_page = pages[-1]
                    _cdp_session = None
                    return _active_page
                _active_page = await _active_ctx.new_page()
                _cdp_session = None
                return _active_page
            except Exception:  # noqa: BLE001
                _active_cdp_browser = None
                _active_ctx = None
                _active_page = None
                _cdp_session = None

        # Option A: Connect to a real running Chrome browser via CDP (zero captcha, real profile!)
        cdp_url = (pb_get("cdp_url") or "").strip()
        if cdp_url:
            browser = await pw.chromium.connect_over_cdp(cdp_url, timeout=10000)
            _active_cdp_browser = browser
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context(viewport=br.VIEWPORT)
            _active_ctx = ctx
            _active_page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            _cdp_session = None
            _active_page.set_default_timeout(30000 if sys.platform.startswith("linux") else 15000)

            def _on_cdp_page(p: Page):
                global _active_page, _cdp_session
                _active_page = p
                _cdp_session = None

            ctx.on("page", _on_cdp_page)
            return _active_page

        # Option B: Managed persistent profile in data/personal_browser/profile/
        args = [
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--disable-default-apps",
            "--disable-infobars",
            "--mute-audio",
        ]
        if sys.platform.startswith("linux"):
            args.extend([
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-software-rasterizer",
                "--renderer-process-limit=2",
            ])
        # Clean non-HeadlessChrome User-Agent matching OS so Google Search / DDG do not flag HeadlessChrome
        clean_ua = (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
            if sys.platform.startswith("linux")
            else "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
        )
        launch_kwargs = {
            "user_data_dir": str(PB_PROFILE_DIR),
            "headless": headless,
            "args": args,
            "ignore_default_args": ["--enable-automation"],
            "viewport": br.VIEWPORT,
            "user_agent": clean_ua,
            "locale": "en-US",
        }
        channels = (["chrome", "chromium", None] if not sys.platform.startswith("linux") else ["chromium", None])
        ctx = None
        last_err = None
        for ch in channels:
            kw = dict(launch_kwargs)
            if ch:
                kw["channel"] = ch
            try:
                ctx = await pw.chromium.launch_persistent_context(**kw)
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
        if ctx is None:
            raise last_err or RuntimeError("Failed to launch persistent Chromium")
        try:
            await ctx.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )
        except Exception:  # noqa: BLE001
            pass
        _active_ctx = ctx
        _active_page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        _cdp_session = None
        _active_page.set_default_timeout(30000 if sys.platform.startswith("linux") else 15000)

        def _on_new_page(p: Page):
            global _active_page, _cdp_session
            _active_page = p
            _cdp_session = None

        ctx.on("page", _on_new_page)
        return _active_page


async def open_signup_tab(pw: Playwright, headless: bool = True) -> Page:
    """Open (or reuse a blank) tab inside My Browser for a Sign Up job without closing My Browser afterwards."""
    global _active_page, _cdp_session
    page = await ensure_page(pw, headless=headless)
    try:
        cur_url = (page.url or "").strip().lower()
    except Exception:  # noqa: BLE001
        cur_url = ""
    if _active_ctx is not None and cur_url and cur_url not in ("about:blank", "chrome://newtab/", "edge://newtab/"):
        page = await _active_ctx.new_page()
        _active_page = page
        _cdp_session = None
    page.set_default_timeout(30000 if sys.platform.startswith("linux") else 15000)
    return page


async def stop_live_view() -> None:
    global _live_server, _live_port
    if _live_server is not None:
        try:
            _live_server.close()
            await _live_server.wait_closed()
        except Exception:  # noqa: BLE001
            pass
        _live_server = None
        _live_port = 0


async def close_browser() -> None:
    global _active_cdp_browser, _active_ctx, _active_page, _cdp_session
    await stop_live_view()
    async with _ctx_lock:
        _cdp_session = None
        if _active_cdp_browser is not None:
            # Disconnect only; keep user's real Chrome window running
            try:
                await _active_cdp_browser.close()
            except Exception:  # noqa: BLE001
                pass
            _active_cdp_browser = None
            _active_ctx = None
            _active_page = None
            return
        if _active_ctx is not None:
            try:
                await _active_ctx.close()
            except Exception:  # noqa: BLE001
                pass
        _active_ctx = None
        _active_page = None


async def reset_profile() -> None:
    await close_browser()
    if PB_PROFILE_DIR.exists():
        shutil.rmtree(PB_PROFILE_DIR, ignore_errors=True)
    PB_PROFILE_DIR.mkdir(parents=True, exist_ok=True)


async def take_screenshot(pw: Playwright, headless: bool = True) -> tuple[bytes | None, str]:
    page = await ensure_page(pw, headless=headless)
    try:
        shot = await page.screenshot(type="jpeg", quality=75, timeout=15000, animations="disabled")
    except Exception:  # noqa: BLE001
        shot = None
    return shot, page.url


def parse_cookie_json(raw_text: str, default_domain: str = ".google.com") -> list[dict]:
    """Parse Cookie-Editor JSON OR raw browser cookie header string (name=val; name2=val2)."""
    txt = (raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```[a-zA-Z]*\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt)

    # 1) Try JSON format first (Cookie-Editor / EditThisCookie / Playwright)
    if txt.startswith("[") or txt.startswith("{"):
        data = json.loads(txt)
        if isinstance(data, dict) and isinstance(data.get("cookies"), list):
            data = data["cookies"]
        if not isinstance(data, list):
            raise ValueError("Expected a JSON list of cookies")
        ss_map = {
            "strict": "Strict",
            "lax": "Lax",
            "none": "None",
            "no_restriction": "None",
            "unspecified": "Lax",
        }
        cleaned: list[dict] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            value = str(item.get("value") if item.get("value") is not None else "")
            domain = str(item.get("domain") or "").strip()
            url = str(item.get("url") or "").strip()
            if not name or (not domain and not url):
                continue
            c: dict = {"name": name, "value": value}
            if name.startswith("__Host-"):
                host = domain.lstrip(".") if domain else "mail.google.com"
                c["url"] = url or f"https://{host}/"
                c["secure"] = True
            elif domain:
                c["domain"] = domain
                c["path"] = str(item.get("path") or "/")
            else:
                c["url"] = url
            if "secure" in item:
                c["secure"] = bool(item["secure"])
            if name.startswith("__Secure-"):
                c["secure"] = True
            if "httpOnly" in item:
                c["httpOnly"] = bool(item["httpOnly"])
            ss = str(item.get("sameSite") or "").strip().lower()
            if ss in ss_map:
                c["sameSite"] = ss_map[ss]
                if c["sameSite"] == "None":
                    c["secure"] = True
            exp = item.get("expires", item.get("expirationDate"))
            if isinstance(exp, (int, float)) and exp > 0:
                c["expires"] = float(exp)
            else:
                c["expires"] = float(time.time() + 180 * 86400)
            cleaned.append(c)
        if not cleaned:
            raise ValueError("No valid cookies found in JSON")
        return cleaned

    # 2) Fallback: Raw cookie header string (e.g. from Via Browser: "SID=...; __Secure-1PSID=...;")
    cleaned = []
    seen = set()
    # Optional domain hint if user pasted "Cookies for xyz.com\n..."
    m_dom = re.search(r"Cookies\s+for\s+([a-zA-Z0-9.\-]+)", txt, re.I)
    host_hint = m_dom.group(1).strip() if m_dom else ""
    if m_dom:
        txt = txt[m_dom.end():].strip()
    dom = default_domain
    if host_hint and not host_hint.endswith("google.com"):
        dom = "." + host_hint.lstrip(".")

    for part in txt.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name or not value or " " in name or "\n" in name or name in seen:
            continue
        seen.add(name)
        default_exp = float(time.time() + 180 * 86400)
        if name.startswith("__Host-"):
            target_host = host_hint or "mail.google.com"
            cleaned.append({
                "name": name,
                "value": value,
                "url": f"https://{target_host}/",
                "secure": True,
                "expires": default_exp,
            })
        else:
            cleaned.append({
                "name": name,
                "value": value,
                "domain": dom,
                "path": "/",
                "secure": True,
                "sameSite": "Lax",
                "expires": default_exp,
            })
    if not cleaned:
        raise ValueError("Could not parse cookies. Send Cookie-Editor JSON or raw cookie string (name=value; ...).")
    return cleaned


async def import_cookies(pw: Playwright, raw_text: str, headless: bool = True) -> tuple[int, bytes | None, str]:
    """Import cookies into the persistent profile and verify by opening Gmail."""
    cookies = parse_cookie_json(raw_text)
    page = await ensure_page(pw, headless=headless)
    await page.context.add_cookies(cookies)
    try:
        await page.goto("https://mail.google.com/", wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(2.5)
    except Exception:  # noqa: BLE001
        pass
    try:
        shot = await page.screenshot(type="jpeg", quality=75, timeout=15000, animations="disabled")
    except Exception:  # noqa: BLE001
        shot = None
    return len(cookies), shot, page.url



# ---------------------------------------------------------------- live web preview server (zero deps)

LIVE_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>My Browser — Live View</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:#0b1020;color:#e6edf7;font-family:system-ui,-apple-system,sans-serif;display:flex;flex-direction:column;min-height:100vh}
  .bar{display:flex;gap:6px;align-items:center;padding:8px 10px;background:#131b31;border-bottom:1px solid #243050;flex-wrap:wrap}
  .dot{width:9px;height:9px;border-radius:50%;background:#22c55e;flex-shrink:0}
  .dot.off{background:#ef4444}
  .st{font-size:12px;color:#93c5fd;flex:1;min-width:140px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .urlrow{display:flex;gap:6px;padding:6px 10px;background:#0f1629;border-bottom:1px solid #1e293b}
  input[type=text]{flex:1;background:#1e293b;color:#f8fafc;border:1px solid #334155;border-radius:8px;padding:7px 10px;font-size:13px;outline:none}
  button{background:#2563eb;color:#fff;border:none;border-radius:8px;padding:7px 11px;font-size:12px;font-weight:600;cursor:pointer}
  button.sec{background:#1e293b;border:1px solid #334155;color:#cbd5e1}
  button:active{opacity:.8}
  .stage{flex:1;display:flex;align-items:center;justify-content:center;padding:6px;overflow:auto;position:relative}
  #screen{max-width:100%;height:auto;border:1px solid #334155;border-radius:8px;cursor:crosshair;background:#000;touch-action:manipulation}
  .ctrl{display:flex;gap:6px;padding:8px 10px;background:#131b31;border-top:1px solid #243050;flex-wrap:wrap;align-items:center}
  .hint{font-size:11px;color:#94a3b8;width:100%}
</style>
</head>
<body>
  <div class="bar">
    <span id="dot" class="dot"></span>
    <span id="st" class="st">Connecting to My Browser…</span>
    <button class="sec" onclick="nav('back')">⬅️</button>
    <button class="sec" onclick="nav('reload')">🔄</button>
    <button class="sec" onclick="scr(-450)">⬆️</button>
    <button class="sec" onclick="scr(450)">⬇️</button>
    <button class="sec" id="pbtn" onclick="togglePause()">⏸ Pause</button>
  </div>
  <div class="urlrow">
    <input id="url" type="text" placeholder="Search Google or enter website (e.g. facebook.com)">
    <button onclick="goUrl()">Go</button>
  </div>
  <div class="stage">
    <img id="screen" alt="Live Browser Screen" src="/frame.jpg">
  </div>
  <div class="ctrl">
    <input id="txt" type="text" placeholder="Type text into focused box…">
    <button onclick="sendText(false)">Type</button>
    <button class="sec" onclick="sendKey('Enter')">Enter</button>
    <button class="sec" onclick="sendKey('Backspace')">⌫</button>
    <div class="hint">Tap anywhere on the screen above to click directly inside My Browser.</div>
  </div>
<script>
const img = document.getElementById('screen');
const stEl = document.getElementById('st');
const urlEl = document.getElementById('url');
const dot = document.getElementById('dot');
let paused = false, busy = false, vw = 1280, vh = 900;

async function post(path, body){
  try {
    await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    setTimeout(tick, 250);
  } catch(e){}
}
function nav(cmd){ post('/nav', {cmd}); }
function scr(dy){ post('/scroll', {dy}); }
function goUrl(){
  let u = urlEl.value.trim();
  if(!u) return;
  if(/^https?:\/\//i.test(u)){
    post('/goto', {url: u});
  } else if(!/\s/.test(u) && (u.includes('.') || /^localhost(:\d+)?/i.test(u))){
    post('/goto', {url: 'https://' + u});
  } else {
    post('/goto', {url: 'https://www.google.com/search?q=' + encodeURIComponent(u)});
  }
}
function sendText(enter){
  const el = document.getElementById('txt');
  if(!el.value) return;
  post('/type', {text: el.value, enter: !!enter});
  el.value = '';
}
function sendKey(key){ post('/key', {key}); }
function togglePause(){
  paused = !paused;
  document.getElementById('pbtn').textContent = paused ? '▶️ Live' : '⏸ Pause';
  if(!paused) tick();
}
img.addEventListener('click', (ev)=>{
  const r = img.getBoundingClientRect();
  const x = Math.round((ev.clientX - r.left) * (vw / r.width));
  const y = Math.round((ev.clientY - r.top) * (vh / r.height));
  const ring = document.createElement('div');
  ring.style.cssText = 'position:fixed;left:'+(ev.clientX-12)+'px;top:'+(ev.clientY-12)+'px;width:24px;height:24px;border:2px solid #38bdf8;border-radius:50%;pointer-events:none;z-index:99';
  document.body.appendChild(ring);
  setTimeout(()=>ring.remove(), 350);
  post('/click', {x, y});
});
document.getElementById('url').addEventListener('keydown', e=>{ if(e.key==='Enter') goUrl(); });
document.getElementById('txt').addEventListener('keydown', e=>{ if(e.key==='Enter') sendText(true); });

async function pollStatus(){
  try {
    const r = await fetch('/status');
    const j = await r.json();
    dot.className = 'dot';
    stEl.textContent = (j.status || 'Live') + (j.url ? ' — ' + j.url : '');
    if(document.activeElement !== urlEl && j.url) urlEl.value = j.url;
    if(j.viewport){ vw = j.viewport[0]; vh = j.viewport[1]; }
  } catch(e){
    dot.className = 'dot off';
    stEl.textContent = 'Disconnected';
  }
}
function tick(){
  if(paused || document.hidden || busy) return;
  busy = true;
  const next = new Image();
  next.onload = ()=>{ img.src = next.src; busy = false; };
  next.onerror = ()=>{ busy = false; };
  next.src = '/frame.jpg?t=' + Date.now();
}
setInterval(tick, 1200);
setInterval(pollStatus, 2500);
pollStatus();
</script>
</body>
</html>
"""


def _lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:  # noqa: BLE001
        return ""


async def _get_live_frame(force: bool = False) -> bytes:
    global _last_frame, _last_frame_ts, _cdp_session
    now = time.monotonic()
    if not force and _last_frame and (now - _last_frame_ts) < 0.7:
        return _last_frame
    async with _frame_lock:
        now = time.monotonic()
        if not force and _last_frame and (now - _last_frame_ts) < 0.7:
            return _last_frame
        if _active_page and not _active_page.is_closed():
            try:
                # Fast CDP screenshot (skips Playwright font/layout wait — 3-5x faster on Termux)
                if _cdp_session is None:
                    _cdp_session = await _active_page.context.new_cdp_session(_active_page)
                res = await asyncio.wait_for(
                    _cdp_session.send(
                        "Page.captureScreenshot",
                        {"format": "jpeg", "quality": 46, "optimizeForSpeed": True},
                    ),
                    timeout=5.0,
                )
                _last_frame = base64.b64decode(res["data"])
                _last_frame_ts = time.monotonic()
            except Exception:  # noqa: BLE001
                _cdp_session = None
                try:
                    _last_frame = await _active_page.screenshot(
                        type="jpeg", quality=48, timeout=6000, animations="disabled"
                    )
                    _last_frame_ts = time.monotonic()
                except Exception:  # noqa: BLE001
                    pass
    return _last_frame


async def _send_http(writer: asyncio.StreamWriter, status: str, ctype: str, body: bytes) -> None:
    hdr = (
        f"HTTP/1.1 {status}\r\n"
        f"Content-Type: {ctype}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    writer.write(hdr + body)
    await writer.drain()


async def _handle_live_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
    except Exception:  # noqa: BLE001
        writer.close()
        return
    try:
        lines = raw_head.decode("latin-1", errors="ignore").split("\r\n")
        req_line = lines[0].split(" ")
        method = req_line[0].upper() if req_line else "GET"
        path = (req_line[1] if len(req_line) > 1 else "/").split("?", 1)[0]
        clen = 0
        for ln in lines[1:]:
            if ln.lower().startswith("content-length:"):
                try:
                    clen = min(int(ln.split(":", 1)[1].strip()), 65536)
                except ValueError:
                    clen = 0
        body = b""
        if clen > 0:
            body = await asyncio.wait_for(reader.readexactly(clen), timeout=5.0)

        if method == "GET" and path in ("/", "/index.html"):
            await _send_http(writer, "200 OK", "text/html; charset=utf-8", LIVE_HTML.encode("utf-8"))
        elif method == "GET" and path == "/frame.jpg":
            frame = await _get_live_frame()
            if frame:
                await _send_http(writer, "200 OK", "image/jpeg", frame)
            else:
                await _send_http(writer, "503 Service Unavailable", "text/plain", b"No frame yet")
        elif method == "GET" and path == "/status":
            cur_url = ""
            if _active_page and not _active_page.is_closed():
                cur_url = _active_page.url
            payload = json.dumps({
                "url": cur_url,
                "status": _live_status,
                "viewport": [br.VIEWPORT["width"], br.VIEWPORT["height"]],
            }).encode("utf-8")
            await _send_http(writer, "200 OK", "application/json", payload)
        elif method == "POST":
            data = json.loads(body.decode("utf-8", errors="ignore") or "{}")
            page = _active_page
            if page and not page.is_closed():
                if path == "/click":
                    await page.mouse.click(float(data.get("x", 0)), float(data.get("y", 0)))
                elif path == "/type":
                    t = str(data.get("text") or "")
                    if t:
                        await page.keyboard.type(t, delay=15)
                    if data.get("enter"):
                        await page.keyboard.press("Enter")
                elif path == "/key":
                    k = str(data.get("key") or "Enter")
                    await page.keyboard.press(k)
                elif path == "/goto":
                    u = str(data.get("url") or "").strip()
                    if u:
                        await page.goto(u, wait_until="domcontentloaded", timeout=25000)
                elif path == "/scroll":
                    dy = int(data.get("dy", 400))
                    await page.mouse.wheel(0, dy)
                elif path == "/nav":
                    cmd = str(data.get("cmd") or "")
                    if cmd == "back":
                        await page.go_back(timeout=15000)
                    elif cmd == "reload":
                        await page.reload(wait_until="domcontentloaded", timeout=25000)
            await _send_http(writer, "200 OK", "application/json", b'{"ok":true}')
        else:
            await _send_http(writer, "404 Not Found", "text/plain", b"Not Found")
    except Exception:  # noqa: BLE001
        try:
            await _send_http(writer, "500 Internal Server Error", "text/plain", b"Error")
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


async def ensure_live_view(pw: Playwright, headless: bool = True) -> tuple[str, str]:
    """Start (or reuse) the live preview server and return (local_url, lan_url)."""
    global _live_server, _live_port
    await ensure_page(pw, headless=headless)
    if _live_server is None:
        for port in range(8765, 8780):
            try:
                _live_server = await asyncio.start_server(_handle_live_client, "0.0.0.0", port)
                _live_port = port
                break
            except OSError:
                continue
        if _live_server is None:
            raise RuntimeError("Could not bind a local port for Live View (8765-8779 busy).")
    local_url = f"http://127.0.0.1:{_live_port}"
    ip = _lan_ip()
    lan_url = f"http://{ip}:{_live_port}" if ip and not ip.startswith("127.") else ""
    return local_url, lan_url

# ---------------------------------------------------------------- interactive AI runner (never auto-cancels)

PB_SYSTEM_PROMPT = """You are the Boss's all-purpose personal browser assistant controlling a persistent Chromium browser (with Gmail and other websites).
You can perform ANY task the Boss asks — not just Gmail: reading/sending/searching emails, browsing any website, researching/checking live info on Google, filling forms, managing accounts, or following saved recipes.
You understand natural Bengali, Banglish, and English instructions. Reply in `ask` and `done` using the same language the Boss used.

You receive the Boss's goal/recipe, recent history, a compact list of visible interactive elements (with numeric `id`), visible page text, and a screenshot.

Return ONLY valid JSON:
{
  "thought": "brief reasoning",
  "current_step": "short label of the exact step you are doing right now (e.g. Step 4/12: Fill date of birth)",
  "completed_step": "optional short label ONLY if a step just finished on the previous turn, else empty string",
  "actions": [
    {"action": "click|type|select|press|goto|scroll|back|wait|ask|done", "id": 12, "value": "...", "secret": false, "desc": "short label"}
  ]
}

Rules:
- Use `goto` with `"value": "https://..."` to open any website (e.g. `https://mail.google.com/`, `https://www.google.com/`, etc.).
- Use `click`, `type`, `select` with the element's numeric `id` from the snapshot.
- Use `press` with `"value": "Enter"` (or `"Tab"`, `"Escape"`).
- Use `scroll` with `"value": "down"` or `"up"` to see more of a long page.
- Use `back` to go back to the previous page.
- Use `wait` with `"seconds": 3` when a page is loading.
- Use `ask` whenever you need ANY input from the Boss (email, password, 2FA/OTP code, captcha, or a decision). Set `"secret": true` for passwords or sensitive codes so Telegram deletes the reply automatically.
- NEVER give up or invent passwords/codes/facts. If something is blocked, unclear, or shows an error, use `ask` to explain the exact problem and ask the Boss what to do.
- Read the ENTIRE goal/recipe carefully and track your progress using `current_step` and `completed_step` so you NEVER skip or repeat steps.
- STRICT ERROR CHECK: Before calling `done`, carefully inspect the screenshot and PAGE TEXT for ANY red error text, validation error, invalid code/input warning, or failure banner. If ANY error is visible, NEVER call `done` — use `ask` to tell the Boss the exact error and ask how to fix it.
- When the Boss's request is genuinely complete with no errors (or you found the full answer they asked for), return `[{"action": "done", "value": "clear, complete answer/summary in the Boss's language"}]` so the bot shows the screenshot & answer to the Boss and asks if anything else is needed.
- You can batch up to 4-5 safe form actions per turn (e.g. filling multiple fields + clicking Submit) to work fast; stop immediately after clicking Next/Sign in/Submit or calling `ask`.
- When typing into an input that already has text (or when Boss asks to clear/replace a field), use `type` — the browser automatically clears existing text (Ctrl+A + Backspace) before typing.
- If an `URGENT LIVE CORRECTION FROM BOSS` appears, OBEY IT IMMEDIATELY as your #1 priority over any older plan or recipe.
"""


AskBossFn = Callable[[str, bool, bytes | None], Awaitable[str]]
ProgressFn = Callable[[str], Awaitable[None]]
ConfirmDoneFn = Callable[[str, bytes | None], Awaitable[tuple[str, str]]]
# ConfirmDoneFn returns ("done_save" | "done_nosave" | "continue", extra_instruction_text)


class PersonalBrowserJob:
    """Interactive persistent browser task runner that NEVER auto-cancels."""

    def __init__(
        self,
        pw: Playwright,
        ask_boss: AskBossFn,
        confirm_done: ConfirmDoneFn,
        progress: ProgressFn,
        *,
        goal: str,
        start_url: str = "",
        recipe: dict | None = None,
        headless: bool = True,
        inbox: list[str] | None = None,
    ):
        self.pw = pw
        self.ask_boss = ask_boss
        self.confirm_done = confirm_done
        self.progress = progress
        self.goal = goal.strip()
        self.start_url = start_url.strip()
        self.recipe = recipe
        self.headless = headless
        self.inbox: list[str] = inbox if inbox is not None else []
        self.live_corrections: list[str] = []
        self.history: list[str] = []
        self.completed_steps: list[str] = []
        self.current_step: str = ''
        self.recorded_steps: list[dict] = []
        self.guide_images: list[bytes] = []
        if recipe and recipe.get("name"):
            for p in pb_recipe_image_paths(recipe["name"])[:4]:
                try:
                    self.guide_images.append(Path(p).read_bytes())
                except Exception:  # noqa: BLE001
                    pass

    async def _think(self, parts: list[dict]) -> dict:
        api_key, main_m, back_m = effective_ai_config()
        if not api_key or not main_m:
            raise RuntimeError("Gemini API key or Main Model is not set in My Browser (or main bot).")
        try:
            return await gemini.generate_json(api_key, main_m, PB_SYSTEM_PROMPT, parts)
        except gemini.GeminiError as e:
            if back_m and back_m != main_m and (e.rate_limited or e.status >= 500):
                await self.progress(f"⚠️ Main model busy, switching to backup ({gemini.short_name(back_m)})…")
                return await gemini.generate_json(api_key, back_m, PB_SYSTEM_PROMPT, parts)
            raise

    async def _shot(self, page: Page) -> bytes | None:
        global _cdp_session
        try:
            if _cdp_session is None:
                _cdp_session = await page.context.new_cdp_session(page)
            res = await asyncio.wait_for(
                _cdp_session.send(
                    "Page.captureScreenshot",
                    {"format": "jpeg", "quality": 55, "optimizeForSpeed": True},
                ),
                timeout=6.0,
            )
            return base64.b64decode(res["data"])
        except Exception:  # noqa: BLE001
            _cdp_session = None
            try:
                return await page.screenshot(type="jpeg", quality=60, timeout=10000, animations="disabled")
            except Exception:  # noqa: BLE001
                return None

    def _drain_inbox(self) -> list[str]:
        if not self.inbox:
            return []
        msgs = list(self.inbox)
        self.inbox.clear()
        for m in msgs:
            self.live_corrections.append(m)
            self.history.append(f"LIVE BOSS CORRECTION: {m}")
        return msgs

    async def run(self) -> tuple[bool, str, list[dict]]:
        page = await ensure_page(self.pw, headless=self.headless)

        if self.start_url:
            await self.progress(f"🌐 Opening {self.start_url}…")
            try:
                await br.open_url(page, self.start_url)
                pb_set("last_url", self.start_url)
            except Exception as e:  # noqa: BLE001
                shot = await self._shot(page)
                reply_txt = await self.ask_boss(
                    f"⚠️ Could not open {self.start_url}: {str(e)[:200]}\n\n"
                    "Boss, send another URL or instruction to continue (or tap Stop Task).",
                    False,
                    shot,
                )
                self.history.append(f"Boss instruction after load error: {reply_txt}")

        step_num = 0
        steps_since_check = 0

        while True:
            step_num += 1
            steps_since_check += 1

            # Never auto-cancel on long tasks: check in with Boss every 25 steps
            if steps_since_check > 25:
                shot = await self._shot(page)
                extra = await self.ask_boss(
                    f"⏸ Boss, I've run 25 steps on this task (current page: {page.url}).\n"
                    "Reply 'continue' to keep going, or tell me what to do next.",
                    False,
                    shot,
                )
                self.history.append(f"Boss guidance: {extra}")
                steps_since_check = 0

            # Always grab latest active page (in case a new tab opened)
            page = await ensure_page(self.pw, headless=self.headless)

            try:
                snap = await br.snapshot(page)
            except Exception as e:  # noqa: BLE001
                shot = await self._shot(page)
                extra = await self.ask_boss(
                    f"⚠️ Page read error: {str(e)[:200]}\nBoss, what should I do next?",
                    False,
                    shot,
                )
                self.history.append(f"Boss guidance after snapshot error: {extra}")
                continue

            shot = await self._shot(page)

            urgent_msgs = self._drain_inbox()
            prompt_lines = [
                f"GOAL: {self.goal}",
                f"CURRENT URL: {snap.get('url', page.url)}",
                f"TITLE: {snap.get('title', '')}",
            ]
            if urgent_msgs:
                prompt_lines.insert(
                    0,
                    "⚡ URGENT LIVE CORRECTION FROM BOSS (EXECUTE THIS IMMEDIATELY OVER EVERYTHING ELSE):\n"
                    + "\n".join(f"- {m}" for m in urgent_msgs),
                )
            brain_blk = pb_brain_prompt_block()
            if brain_blk:
                prompt_lines.append(brain_blk)
            if self.recipe:
                if (self.recipe.get("instructions") or "").strip():
                    prompt_lines.append("RECIPE INSTRUCTIONS:\n" + self.recipe["instructions"].strip())
                if (self.recipe.get("ai_plan") or "").strip():
                    prompt_lines.append("RECIPE PLAN:\n" + self.recipe["ai_plan"].strip())
            if self.completed_steps or self.current_step:
                chk_lines = ["STEP CHECKLIST PROGRESS:"]
                for ci, cs in enumerate(self.completed_steps[-20:], 1):
                    chk_lines.append(f"[x] {ci}. {cs}")
                if self.current_step:
                    chk_lines.append(f"[>] Current: {self.current_step}")
                prompt_lines.append("\n".join(chk_lines))
            if self.history:
                prompt_lines.append("RECENT HISTORY:\n" + "\n".join(self.history[-20:]))
            elems = snap.get("elements") or []
            prompt_lines.append(
                "INTERACTIVE ELEMENTS:\n" + "\n".join(br.element_line(e) for e in elems[:150])
            )
            body_txt = (snap.get("text") or "").strip()
            if body_txt:
                prompt_lines.append("PAGE TEXT:\n" + body_txt[:3500])

            parts = [gemini.text_part("\n\n".join(prompt_lines))]
            if shot:
                parts += [gemini.text_part("Current browser screenshot:"), gemini.image_part(shot)]
            if self.guide_images and step_num <= 20:
                for gi, gb in enumerate(self.guide_images, 1):
                    parts += [
                        gemini.text_part(f"Marked recipe screenshot #{gi} (colored marks show target):"),
                        gemini.image_part(gb),
                    ]

            global _live_status
            _live_status = f"Step {step_num}: Analyzing page…"
            await self.progress(f"🤖 Step {step_num}: Analyzing page…")
            try:
                decision = await self._think(parts)
            except Exception as e:  # noqa: BLE001
                extra = await self.ask_boss(
                    f"⚠️ AI Error: {str(e)[:240]}\n\nBoss, tap Retry by replying 'retry' or send an instruction.",
                    False,
                    shot,
                )
                self.history.append(f"Boss after AI error: {extra}")
                continue

            done_step = str(decision.get("completed_step") or "").strip()
            if done_step and done_step not in self.completed_steps:
                self.completed_steps.append(done_step[:120])
            cur_step = str(decision.get("current_step") or "").strip()
            if cur_step:
                self.current_step = cur_step[:120]
                _live_status = f"📌 {self.current_step}"
                await self.progress(f"📌 {self.current_step}")

            actions = decision.get("actions")
            if not isinstance(actions, list):
                actions = [decision] if decision.get("action") else []
            actions = [a for a in actions if isinstance(a, dict)][:5]

            if not actions:
                extra = await self.ask_boss(
                    "⚠️ AI did not return an action for this page.\nBoss, what should I do next?",
                    False,
                    shot,
                )
                self.history.append(f"Boss instruction: {extra}")
                continue

            by_id = {e["id"]: e for e in elems}
            for act in actions:
                if self.inbox:
                    await self.progress('💬 Live message from Boss received — adjusting immediately…')
                    break
                action = str(act.get("action") or "").lower().strip()
                val = str(act.get("value") or "")
                desc = str(act.get("desc") or f"{action} {val}".strip())[:90]

                if action == "done":
                    final_shot = await self._shot(page)
                    mode, extra = await self.confirm_done(
                        val or "I think the requested task is complete.",
                        final_shot,
                    )
                    if mode in ("done_save", "done_nosave"):
                        try:
                            host = urlsplit(page.url).netloc or ""
                            await pb_brain_reflect(self.goal, self.live_corrections, self.history, site=host)
                        except Exception:  # noqa: BLE001
                            pass
                        return (mode == "done_save"), val or "Completed", self.recorded_steps
                    # Boss asked for more work — keep going in the exact same session!
                    self.history.append(f"Boss follow-up instruction: {extra}")
                    self.goal = f"{self.goal}\nFollow-up from Boss: {extra}"
                    steps_since_check = 0
                    break

                if action == "ask":
                    is_secret = bool(act.get("secret")) or any(
                        w in val.lower() for w in ("password", "passcode", "otp", "code", "pin")
                    )
                    cur_shot = await self._shot(page)
                    answer = await self.ask_boss(val or "Boss, please provide the next input:", is_secret, cur_shot)
                    safe_log = "***" if is_secret else answer[:80]
                    self.history.append(f"Asked Boss '{val[:60]}' -> got '{safe_log}'")
                    # If Boss answered a secret/value, include it clearly in next turn context (in memory only)
                    if is_secret:
                        self.history.append(f"LATEST USER INPUT FOR FORM: {answer}")
                    break

                if action == "goto":
                    await self.progress(f"🌐 Opening {val[:60]}…")
                    try:
                        await br.open_url(page, val)
                        self.history.append(f"Opened {val}")
                        self.recorded_steps.append({"action": "goto", "value": val, "desc": desc})
                    except Exception as e:  # noqa: BLE001
                        err_shot = await self._shot(page)
                        extra = await self.ask_boss(
                            f"⚠️ Failed to open {val}: {str(e)[:200]}\nBoss, what should I do next?",
                            False,
                            err_shot,
                        )
                        self.history.append(f"Boss after goto error: {extra}")
                    break

                if action == "scroll":
                    direction = (val or "down").lower().strip()
                    dy = -550 if direction == "up" else 550
                    await self.progress(f"📜 Scrolling {direction}…")
                    try:
                        await page.mouse.wheel(0, dy)
                        await asyncio.sleep(0.7)
                        self.history.append(f"Scrolled {direction}")
                        self.recorded_steps.append({"action": "scroll", "value": direction, "desc": desc})
                    except Exception:  # noqa: BLE001
                        pass
                    break

                if action == "back":
                    await self.progress("⬅️ Going back…")
                    try:
                        await page.go_back(timeout=15000)
                        await br.settle(page)
                        self.history.append("Went back")
                    except Exception:  # noqa: BLE001
                        pass
                    break

                if action == "wait":
                    secs = max(1.0, min(float(act.get("seconds") or 3), 20.0))
                    await self.progress(f"⏳ Waiting {secs:.0f}s…")
                    await asyncio.sleep(secs)
                    self.history.append(f"Waited {secs:.0f}s")
                    continue

                if action == "press":
                    key = val or "Enter"
                    await self.progress(f"⌨️ Pressing {key}…")
                    try:
                        await page.keyboard.press(key)
                        await br.settle(page)
                        self.history.append(f"Pressed {key}")
                        self.recorded_steps.append({"action": "press", "value": key, "desc": desc})
                    except Exception as e:  # noqa: BLE001
                        err_shot = await self._shot(page)
                        extra = await self.ask_boss(
                            f"⚠️ Key press failed ({key}): {str(e)[:180]}\nBoss, what next?",
                            False,
                            err_shot,
                        )
                        self.history.append(f"Boss after press error: {extra}")
                    break

                # Element action: click / type / select
                eid = act.get("id")
                el = by_id.get(eid) if isinstance(eid, int) else None
                if not el:
                    err_shot = await self._shot(page)
                    extra = await self.ask_boss(
                        f"⚠️ Could not find element #{eid} ({desc}) on this page.\nBoss, what should I do next?",
                        False,
                        err_shot,
                    )
                    self.history.append(f"Boss after missing element: {extra}")
                    break

                loc = page.locator(f'[data-agent-id="{eid}"]').first
                await self.progress(f"▶️ {desc}")
                try:
                    if action == "type":
                        try:
                            await loc.click(timeout=5000)
                            await page.keyboard.press("Control+A")
                            await page.keyboard.press("Backspace")
                        except Exception:  # noqa: BLE001
                            pass
                    await br.do_action(page, action, loc, val)
                    await br.settle(page, quick=True)
                    logged_val = "***" if el.get("type") == "password" else val[:60]
                    self.history.append(f"Done: {desc}" + (f" ({logged_val})" if action == "type" else ""))
                    self.recorded_steps.append({
                        "action": action,
                        "value": "" if el.get("type") == "password" else val,
                        "desc": desc,
                    })
                except Exception as e:  # noqa: BLE001
                    err_shot = await self._shot(page)
                    extra = await self.ask_boss(
                        f"⚠️ Action failed ({desc}): {str(e)[:200]}\nBoss, tell me what to do next.",
                        False,
                        err_shot,
                    )
                    self.history.append(f"Boss after action error: {extra}")
                    break
