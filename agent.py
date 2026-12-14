"""The AI sign up agent.

Loop: look at the page (element list + screenshot) -> ask Gemini for one
action -> do it -> repeat, until Gemini says the account is created.
Anything only the user knows (verification code, password, name...) is
asked through Telegram. Successful runs are saved as a recipe per site so
the next sign up on that site can replay the steps without the AI.
"""
import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable
from urllib.parse import urlsplit

import browser as br
from gemini import image_part, text_part
import store

AskFn = Callable[[str, bool], Awaitable[str]]          # (question, is_secret) -> answer
ProgressFn = Callable[[str], Awaitable[None]]
ThinkFn = Callable[[str, list], Awaitable[dict]]       # (system, parts) -> json

ELEMENT_ACTIONS = {"click", "fill", "type", "select", "check"}
PAGE_ACTIONS = {"press", "scroll", "goto", "wait"}
SECRET_KEYS = {"password", "code", "otp", "pin", "link"}
PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")

QUESTIONS = {
    "password": "Please send the password to use for this site.",
    "code": "Please send the verification code from your email.",
    "otp": "Please send the OTP code you received.",
    "link": "Please copy and send the verification link from your email.",
    "name": "Which name should be used for the account?",
    "first_name": "Please send the first name.",
    "last_name": "Please send the last name.",
    "username": "Please send the username to use.",
    "phone": "Please send the phone number, including the country code.",
}

ACTION_LABEL = {
    "click": "Clicking",
    "fill": "Entering text",
    "type": "Typing",
    "select": "Selecting",
    "check": "Ticking",
    "press": "Pressing key",
    "scroll": "Scrolling down",
    "goto": "Opening link",
    "wait": "Waiting",
    "ask_user": "Requesting input",
    "done": "Verifying completion",
    "fail": "Stopping",
}

SYSTEM = """You are a careful browser agent. Your only job: create a new account (sign up) on the
website for the user, using the user's email address, then stop.

Every turn you receive: the goal, the user's notes, which data keys are already known, the history of
your previous actions, the current URL/title, a text excerpt of the page, a numbered list of the
visible interactive elements, and a screenshot. Choose exactly ONE next action and answer with JSON:

{"thought": "<one short sentence, English>",
 "action": "click|fill|type|select|check|press|scroll|goto|wait|ask_user|done|fail",
 "id": <element number for click/fill/type/select/check>,
 "value": "<text for fill/type/select, key name for press e.g. Enter, url for goto>",
 "seconds": <for wait>,
 "key": "<for ask_user: short lowercase data key, e.g. code, password, name, link, phone>",
 "question": "<for ask_user: a short, polite question for the user, in English>",
 "reason": "<for done/fail: one short professional sentence for the user, in English>"}

Rules:
- Never type the user's personal data literally. Use placeholders: {{email}}, {{password}},
  {{code}}, {{name}}, {{first_name}}, {{last_name}}, {{username}}, {{phone}}. The program fills them
  in and will ask the user for any that are not known yet. Never invent a password or personal data.
- Prefer signing up with email. Do NOT use "Continue with Google/Apple/Facebook/GitHub" or any social
  login unless the notes say so. If the page is a login page, look for "Sign up"/"Create account".
- Close cookie banners or popups only if they block what you need.
- When the site says a code was sent to the email, use ask_user with key "code", then enter it.
  For several one-character boxes, use action "type" on the FIRST box with value {{code}}.
  If the email contains a link instead of a code, use ask_user with key "link", then goto {{link}}.
- Tick required "I agree to the terms" checkboxes. Leave marketing/newsletter boxes unticked.
- If a CAPTCHA, "verify you are human" check, or a phone-only verification you cannot complete
  appears, return fail and say so in reason. Never try to solve or bypass a CAPTCHA.
- If the site says the email is already registered, return fail and say so.
- If an action fails twice, try a different approach (another element, press Enter, scroll) instead
  of repeating it. Use wait if the page is still loading.
- Return done as soon as the account is clearly created: a dashboard, a welcome/onboarding screen,
  or "account created". Optional onboarding questions after that are not needed; just return done.
- Elements marked (below, scroll) are off screen but you can still act on them by id.
"""


@dataclass
class Result:
    ok: bool
    message: str
    screenshot: bytes | None = None
    recipe_saved: bool = False
    used_recipe: bool = False
    steps_taken: int = 0
    data_keys: list = field(default_factory=list)


def domain_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


class SignupJob:
    def __init__(self, pw, think: ThinkFn, ask: AskFn, progress: ProgressFn, *,
                 url: str, email: str, data: dict | None = None, notes: str = "",
                 hint_image: bytes | None = None, proxy: dict | None = None,
                 headless: bool = True, use_recipes: bool = True, max_steps: int = 30):
        self.pw, self.think, self.ask, self.progress = pw, think, ask, progress
        self.url, self.notes, self.hint = url, notes, hint_image
        self.proxy, self.headless = proxy, headless
        self.use_recipes, self.max_steps = use_recipes, max_steps
        self.data = {"email": email, **(data or {})}
        self.history: list[str] = []
        self.steps: list[dict] = []
        self.page = None

    # ------------------------------------------------------------ helpers

    async def _value(self, template: str) -> str:
        template = str(template or "")
        for key in PLACEHOLDER.findall(template):
            k = key.lower()
            if k not in self.data:
                q = QUESTIONS.get(k, f"What should be entered for '{k}'?")
                self.data[k] = (await self.ask(q, k in SECRET_KEYS)).strip()
        return PLACEHOLDER.sub(lambda m: self.data[m.group(1).lower()], template)

    async def _shot(self) -> bytes | None:
        try:
            return await self.page.screenshot(type="jpeg", quality=70)
        except Exception:  # noqa: BLE001
            return None

    def _track_new_tabs(self, page):
        def on_page(p):
            self.page = p
        page.context.on("page", on_page)

    # ------------------------------------------------------------ recipe replay

    async def _replay(self, recipe: dict) -> bool:
        steps = recipe.get("steps", [])
        await self.progress(f"📚 Saved recipe found ({len(steps)} steps). Running it without AI.")
        misses = 0
        for i, st in enumerate(steps, 1):
            a = st["action"]
            try:
                if a == "ask_user":
                    key = st["key"]
                    if key not in self.data:
                        self.data[key] = (await self.ask(st["question"], key in SECRET_KEYS)).strip()
                elif a in ELEMENT_ACTIONS:
                    await self.progress(f"📚 Recipe step {i}/{len(steps)}: {st.get('desc', a)}")
                    loc = await br.resolve(self.page, st["locator"])
                    await br.do_action(self.page, a, loc, await self._value(st.get("value", "")))
                else:
                    await br.do_action(self.page, a, None, await self._value(st.get("value", "")),
                                       st.get("seconds", 0))
                self.steps.append(st)
                self.history.append(f"(recipe) {a} {st.get('desc', '')} -> ok")
                misses = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                # A click that isn't there (e.g. a cookie banner that didn't show) can be skipped once.
                if a == "click" and misses == 0 and i < len(steps):
                    misses += 1
                    self.history.append(f"(recipe) skipped missing click '{st.get('desc', '')}'")
                    continue
                await self.progress(f"⚠️ Recipe step {i} did not match. Continuing with AI.")
                self.history.append(f"(recipe step {i} failed: {str(e)[:120]}; continue with AI)")
                return False
        return True

    # ------------------------------------------------------------ AI loop

    def _prompt(self, snap: dict, step: int) -> str:
        known = ", ".join(sorted(self.data.keys()))
        hist = "\n".join(self.history[-15:]) or "(nothing yet)"
        elements = "\n".join(br.element_line(e) for e in snap["elements"]) or "(no interactive elements)"
        return (
            f"GOAL: sign up for a new account at {self.url} using {{{{email}}}}.\n"
            f"USER NOTES: {self.notes or '(none)'}\n"
            f"KNOWN DATA KEYS: {known}\n"
            f"STEP {step} of {self.max_steps}\n\n"
            f"HISTORY:\n{hist}\n\n"
            f"URL: {snap['url']}\nTITLE: {snap['title']}\n\n"
            f"PAGE TEXT (excerpt):\n{snap['text']}\n\n"
            f"ELEMENTS:\n{elements}\n"
        )

    async def _ai_loop(self, start_step: int = 1) -> Result:
        errors_in_row = 0
        last_sig, same_count = None, 0
        for step in range(start_step, self.max_steps + 1):
            snap = await br.snapshot(self.page)
            shot = await self._shot()
            parts = [text_part(self._prompt(snap, step))]
            if shot:
                parts += [text_part("Current screenshot:"), image_part(shot)]
            if self.hint and step <= start_step + 2:
                parts += [text_part("Reference screenshot sent by the user (hint):"),
                          image_part(self.hint)]

            decision = await self.think(SYSTEM, parts)
            action = str(decision.get("action", "")).lower().strip()
            el_id = decision.get("id")
            el = next((e for e in snap["elements"] if str(e["id"]) == str(el_id)), None)
            what = ""
            if el:
                what = el.get("text") or el.get("label") or el.get("placeholder") or el.get("aria") \
                    or el.get("name") or el.get("type") or el["tag"]
            await self.progress(f"🤖 Step {step}: {ACTION_LABEL.get(action, action)}"
                                + (f" ({what[:40]})" if what else ""))

            if action == "done":
                return await self._finish(True, decision.get("reason") or "Account created.")
            if action == "fail":
                return await self._finish(False, decision.get("reason") or "The AI could not complete the sign up.")

            if action == "ask_user":
                key = re.sub(r"[^a-z0-9_]", "_", str(decision.get("key") or "answer").lower())
                question = decision.get("question") or QUESTIONS.get(key, "Please reply:")
                self.data[key] = (await self.ask(question, key in SECRET_KEYS)).strip()
                self.steps.append({"action": "ask_user", "key": key, "question": question})
                self.history.append(f"{step}. ask_user key={key} -> user answered")
                errors_in_row = 0
                continue

            template = str(decision.get("value") or "")
            sig = (action, str(el_id), template)
            same_count = same_count + 1 if sig == last_sig else 1
            last_sig = sig

            try:
                if action in ELEMENT_ACTIONS:
                    if not el:
                        raise ValueError(f"element {el_id} not found in list")
                    loc = br.by_agent_id(self.page, el_id)
                    await br.do_action(self.page, action, loc, await self._value(template))
                    self.steps.append({"action": action, "locator": br.locator_spec(el),
                                       "value": template, "desc": what[:60]})
                elif action in PAGE_ACTIONS:
                    await br.do_action(self.page, action, None, await self._value(template),
                                       decision.get("seconds", 0))
                    if action != "wait":
                        self.steps.append({"action": action, "value": template})
                else:
                    raise ValueError(f"unknown action '{action}'")
                note = " (same action repeated, try something else)" if same_count >= 3 else ""
                self.history.append(f"{step}. {action} [{el_id}] '{what[:40]}' value='{template}' -> ok{note}")
                errors_in_row = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                errors_in_row += 1
                self.history.append(f"{step}. {action} [{el_id}] value='{template}' -> ERROR {str(e)[:150]}")
                if errors_in_row >= 4:
                    return await self._finish(False, "Stopped after several consecutive failed actions.")
        return await self._finish(False, f"Stopped: not finished within {self.max_steps} steps.")

    async def _finish(self, ok: bool, message: str) -> Result:
        shot = await self._shot()
        saved = False
        if ok and self.use_recipes and self.steps:
            store.save_recipe(domain_of(self.url), {
                "domain": domain_of(self.url),
                "start_url": self.url,
                "saved_at": time.strftime("%Y-%m-%d %H:%M"),
                "steps": self.steps,
            })
            saved = True
        return Result(ok, message, shot, saved, steps_taken=len(self.history),
                      data_keys=sorted(self.data.keys()))

    # ------------------------------------------------------------ entry point

    async def run(self) -> Result:
        browser = await br.launch(self.pw, self.proxy, self.headless)
        try:
            self.page = await br.new_page(browser)
            self._track_new_tabs(self.page)
            await self.progress("🌐 Opening the site in a fresh browser")
            await br.open_url(self.page, self.url)

            used_recipe = False
            recipe = store.load_recipe(domain_of(self.url)) if self.use_recipes else None
            if recipe:
                used_recipe = True
                await self._replay(recipe)
                # one AI look afterwards to confirm the account really exists
            result = await self._ai_loop(start_step=1)
            result.used_recipe = used_recipe
            return result
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            shot = await self._shot() if self.page else None
            first_line = (str(e).strip().splitlines() or ["Unknown error"])[0]
            return Result(False, f"Error: {first_line[:300]}", shot)
        finally:
            try:
                await browser.close()
            except Exception:  # noqa: BLE001
                pass
