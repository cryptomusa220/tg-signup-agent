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
import json
import re
import shutil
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

PB_DEFAULTS = {
    "gemini_api_key": "",
    "main_model": "",
    "backup_model": "",
    "active_recipe": "",
    "last_url": "https://mail.google.com/",
}

_pb_lock = threading.Lock()
_ctx_lock = asyncio.Lock()
_active_ctx: BrowserContext | None = None
_active_page: Page | None = None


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
    """Open (or reuse) the single persistent Chromium profile (direct connection, no proxy)."""
    global _active_ctx, _active_page
    _ensure_pb_dirs()
    async with _ctx_lock:
        if _active_ctx is not None:
            try:
                pages = _active_ctx.pages
                if _active_page and not _active_page.is_closed():
                    return _active_page
                if pages:
                    _active_page = pages[-1]
                    return _active_page
                _active_page = await _active_ctx.new_page()
                return _active_page
            except Exception:  # noqa: BLE001
                _active_ctx = None
                _active_page = None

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
        launch_kwargs = {
            "user_data_dir": str(PB_PROFILE_DIR),
            "headless": headless,
            "args": args,
            "ignore_default_args": ["--enable-automation"],
            "viewport": br.VIEWPORT,
            "locale": "en-US",
        }
        # Prefer real Chrome (PC) or full Chromium channel (new headless, not headless_shell)
        # so Google Sign-In does not flag the browser as automated/insecure.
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
        _active_page.set_default_timeout(30000 if sys.platform.startswith("linux") else 15000)

        def _on_new_page(p: Page):
            global _active_page
            _active_page = p

        ctx.on("page", _on_new_page)
        return _active_page


async def close_browser() -> None:
    global _active_ctx, _active_page
    async with _ctx_lock:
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
        if name.startswith("__Host-"):
            target_host = host_hint or "mail.google.com"
            cleaned.append({
                "name": name,
                "value": value,
                "url": f"https://{target_host}/",
                "secure": True,
            })
        else:
            cleaned.append({
                "name": name,
                "value": value,
                "domain": dom,
                "path": "/",
                "secure": True,
                "sameSite": "Lax",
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


# ---------------------------------------------------------------- interactive AI runner (never auto-cancels)

PB_SYSTEM_PROMPT = """You control the user's personal persistent Chromium browser (which keeps Gmail & site logins).
You receive the user's goal/recipe, recent history, a compact list of visible interactive elements (with numeric `id`), and a screenshot.

Return ONLY valid JSON:
{
  "thought": "brief reasoning",
  "actions": [
    {"action": "click|type|select|press|goto|wait|ask|done", "id": 12, "value": "...", "secret": false, "desc": "short label"}
  ]
}

Rules:
- Use `goto` with `"value": "https://..."` to navigate to a URL.
- Use `click`, `type`, `select` with the element's numeric `id` from the snapshot.
- Use `press` with `"value": "Enter"` (or `"Tab"`, `"Escape"`).
- Use `wait` with `"seconds": 3` when a page is loading.
- Use `ask` whenever you need ANY input from the user (email address, password, 2FA/OTP code, phone prompt confirmation like "Tap Yes on your phone with number 42", captcha help, or a decision). Set `"secret": true` for passwords or sensitive codes so Telegram deletes the user's reply automatically. Put a clear question in `"value"`.
- NEVER give up or invent passwords/codes. If something is blocked, unclear, or shows an error, use `ask` to explain the exact problem to the Boss and ask what to do.
- When you believe the user's goal is achieved, return `[{"action": "done", "value": "short summary of what was accomplished"}]` so the bot can show the screenshot to the Boss and confirm whether more steps are needed.
- Execute at most 1-3 safe actions per turn; stop immediately after clicking Next/Sign in/Submit or calling `ask`.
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
    ):
        self.pw = pw
        self.ask_boss = ask_boss
        self.confirm_done = confirm_done
        self.progress = progress
        self.goal = goal.strip()
        self.start_url = start_url.strip()
        self.recipe = recipe
        self.headless = headless
        self.history: list[str] = []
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
        try:
            return await page.screenshot(type="jpeg", quality=72, timeout=12000, animations="disabled")
        except Exception:  # noqa: BLE001
            return None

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

            prompt_lines = [
                f"GOAL: {self.goal}",
                f"CURRENT URL: {snap.get('url', page.url)}",
                f"TITLE: {snap.get('title', '')}",
            ]
            if self.recipe:
                if (self.recipe.get("instructions") or "").strip():
                    prompt_lines.append("RECIPE INSTRUCTIONS:\n" + self.recipe["instructions"].strip())
                if (self.recipe.get("ai_plan") or "").strip():
                    prompt_lines.append("RECIPE PLAN:\n" + self.recipe["ai_plan"].strip())
            if self.history:
                prompt_lines.append("RECENT HISTORY:\n" + "\n".join(self.history[-12:]))
            elems = snap.get("elements") or []
            prompt_lines.append(
                "INTERACTIVE ELEMENTS:\n" + "\n".join(br.element_line(e) for e in elems[:110])
            )
            body_txt = (snap.get("text") or "").strip()
            if body_txt:
                prompt_lines.append("PAGE TEXT:\n" + body_txt[:1500])

            parts = [gemini.text_part("\n\n".join(prompt_lines))]
            if shot:
                parts += [gemini.text_part("Current browser screenshot:"), gemini.image_part(shot)]
            if self.guide_images and step_num <= 8:
                for gi, gb in enumerate(self.guide_images, 1):
                    parts += [
                        gemini.text_part(f"Marked recipe screenshot #{gi} (colored marks show target):"),
                        gemini.image_part(gb),
                    ]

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

            actions = decision.get("actions")
            if not isinstance(actions, list):
                actions = [decision] if decision.get("action") else []
            actions = [a for a in actions if isinstance(a, dict)][:3]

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
                action = str(act.get("action") or "").lower().strip()
                val = str(act.get("value") or "")
                desc = str(act.get("desc") or f"{action} {val}".strip())[:90]

                if action == "done":
                    final_shot = await self._shot(page)
                    mode, extra = await self.confirm_done(
                        val or "I think the requested task is complete.",
                        final_shot,
                    )
                    if mode == "done_save":
                        return True, val or "Completed", self.recorded_steps
                    if mode == "done_nosave":
                        return False, val or "Completed", self.recorded_steps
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
                    await br.do_action(page, action, loc, val)
                    await br.settle(page, quick=(action == "type"))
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
