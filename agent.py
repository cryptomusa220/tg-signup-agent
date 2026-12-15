"""The AI sign up agent.

Loop: look at the page (element list + screenshot) -> ask Gemini for the next
actions (usually several, e.g. fill every field then click Continue) -> do
them -> repeat, until Gemini says the account is created. Anything only the
user knows (verification code, password...) is asked through Telegram.
Successful runs are saved as a recipe per site so the next sign up on that
site can replay the steps without the AI.
"""
import asyncio
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable
from urllib.parse import urlsplit

import browser as br
import userdata as pf
import store
from gemini import image_part, text_part

AskFn = Callable[[str, bool], Awaitable[str]]          # (question, is_secret) -> answer
ProgressFn = Callable[[str], Awaitable[None]]
PhotoFn = Callable[[bytes, str], Awaitable[None]]
ThinkFn = Callable[[str, list], Awaitable[dict]]       # (system, parts) -> json

ELEMENT_ACTIONS = {"click", "fill", "type", "select", "check"}
PAGE_ACTIONS = {"press", "scroll", "goto", "wait"}
TERMINAL = {"done", "fail", "ask_user"}
PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
MAX_BATCH = 8
OPTIONAL_NAME_KEYS = {"first_name", "last_name", "name"}
OPTIONAL_CARD_KEYS = {
    "card_number", "card_expiry", "card_expiry_full",
    "card_exp_month", "card_exp_month_plain", "card_exp_year", "card_exp_year_full",
    "card_cvv", "zip_code",
}
WAITLIST_RE = re.compile(r"\bwait\s*list\b", re.I)
CARD_ERROR_RE = re.compile(
    r"(card\s+(was\s+)?(declined|invalid|rejected|expired|not\s+supported|couldn['’]?t|could\s+not|cannot|failed)"
    r"|declined"
    r"|invalid\s+(card|number|expir|cvv|cvc|security|zip|postal)"
    r"|unable\s+to\s+(verify|process|charge|authorize)"
    r"|try\s+(adding\s+)?(a\s+)?(different|another)\s+card"
    r"|double[-\s]check\s+your\s+card"
    r"|payment\s+(failed|declined|error|method)"
    r"|couldn['’]?t\s+verify|could\s+not\s+verify|verification\s+failed"
    r"|something\s+went\s+wrong)",
    re.I,
)


class _WaitlistStop(Exception):
    """Internal signal to immediately cancel a sign up when a waitlist page appears."""


CARD_SUCCESS_RE = re.compile(
    r"(payment\s+successful|card\s+(verified|confirmed|accepted|approved)|age\s+verified|verification\s+(successful|complete))",
    re.I,
)
MAX_CARD_ATTEMPTS_PER_RUN = 3
TOO_MANY_ATTEMPTS_RE = re.compile(
    r"(too\s+many\s+(failed\s+)?(attempts|tries|requests)|try\s+again\s+later|temporarily\s+(locked|blocked)|limit\s+(reached|exceeded))",
    re.I,
)


class _CardExhausted(Exception):
    """Internal signal when a credit card fails and no non-cooldown backup cards remain."""

ACTION_LABEL = {
    "click": "Clicking",
    "fill": "Entering",
    "type": "Typing",
    "select": "Selecting",
    "check": "Ticking",
    "press": "Pressing key",
    "scroll": "Scrolling",
    "goto": "Opening link",
    "wait": "Waiting",
    "ask_user": "Requesting input",
    "done": "Completed",
    "fail": "Stopping",
}

SYSTEM = """You are an expert browser automation agent. Your only job: create a new account (sign up)
on the website for the user, with the user's email address, as efficiently as possible, then stop.

Each turn you receive: the goal, the user's notes, the known data, the history of previous actions
(with whether the page changed), the URL/title, a page text excerpt, a numbered list of visible
interactive elements, and a screenshot. Reply with JSON:

{"thought": "<one short sentence>",
 "actions": [ <1 to 8 actions, executed in order> ]}

Each action is one of:
 {"action": "fill",   "id": N, "value": "..."}     type into a text/email/password/date input
 {"action": "type",   "id": N, "value": "..."}     click then type key by key (split OTP boxes)
 {"action": "select", "id": N, "value": "..."}     pick an option in a <select> or a custom dropdown
 {"action": "check",  "id": N}                     tick a checkbox/radio
 {"action": "click",  "id": N}                     click a button/link/element
 {"action": "press",  "value": "Enter"}            press a key
 {"action": "scroll"}                               scroll down
 {"action": "wait",   "seconds": 3}                wait for loading
 {"action": "goto",   "value": "https://..."}      open a URL
 {"action": "ask_user", "key": "code", "question": "..."}   ask the user (must be the LAST action)
 {"action": "done", "reason": "..."}               account created (must be the ONLY action)
 {"action": "fail", "reason": "..."}               cannot continue (must be the ONLY action)

EFFICIENCY RULES
- Fill ALL fields of the current form in ONE turn (name, email, password, date of birth, checkboxes),
  then put the submit/continue click as the LAST action of the same turn.
- Element numbers are only valid for the current page. Never act after a click that loads a new page.
- If the history says "page did not change" after a click, do not repeat the same click: look for a
  validation error, an unfilled REQUIRED field, an unticked terms box, or a DISABLED button, and fix it.

DATA RULES
- Never type personal data literally. Use placeholders: {{email}}, {{password}}, {{code}},
  {{first_name}}, {{last_name}}, {{name}}, {{username}}, {{phone}}, {{card_number}}, {{card_expiry}} (MM/YY),
  {{card_expiry_full}} (MM/YYYY), {{card_exp_month}} (MM), {{card_exp_month_plain}} (M),
  {{card_exp_year}} (YY), {{card_exp_year_full}} (YYYY), {{card_cvv}}, {{zip_code}}, {{referral_code}}.
- Date of birth: {{dob_day}} (08), {{dob_day_plain}} (8), {{dob_month}} (08), {{dob_month_plain}} (8),
  {{dob_month_name}} (August), {{dob_month_short}} (Aug), {{dob_year}}, {{dob_iso}} (YYYY-MM-DD, for
  <input type=date>), {{dob}} (DD/MM/YYYY), {{dob_us}} (MM/DD/YYYY). Look at the options="..." of each
  dropdown and choose the placeholder in the same format.
- Unknown values are asked automatically when a placeholder is used. Never invent passwords or data.

TYPICAL FLOW (most sites)
 1. Enter the email, click Continue -> a code is emailed.
 2. ask_user for the code, enter it, click Continue/Verify.
 3. Fill first name, last name and date of birth (and password if asked), tick terms, click
    Continue/Create -> account created.
Each of these pages should take ONE turn (two for the code: ask, then enter and continue).

SITE RULES
- Prefer email sign up. Never use "Continue with Google/Apple/Facebook/GitHub" unless the notes say so.
  On a login page, look for "Sign up" / "Create account".
- Accept cookie banners in the same turn as other actions if they block the page.
- Verification code sent by email: ask_user with key "code". For several one-character boxes, use
  "type" on the FIRST box with {{code}}. Most sites continue automatically once the code is entered;
  still add the Continue/Verify click after it (it is skipped automatically if the page moves on).
  If the email contains a link instead, ask_user key "link",
  then goto {{link}}.
- Email & 6-digit verification code: fill "Mobile number or email" with {{email}} and click "Continue".
  On the 6-digit code page ("enter the 6-digit code"), ask_user key "code", then use "type" (key by key)
  on the FIRST of the 6 split boxes with {{code}}, leave "Remember this device" checked, and click "Confirm".
- Name and date of birth: some sites ask for birthday alone (Month={{dob_month_name}}, Day={{dob_day_plain}},
  Year={{dob_year}}) without name fields, or ask for name on a separate page later (or not at all). Fill
  only the fields visible on the current page and click "Confirm" (or "Continue"); never fail just because
  a name field is absent.
- Age confirmation ("Confirm your age"): ONLY IF a "Confirm your age" page appears (showing "Upload ID photos"
  and "Use a credit card"), click "Use a credit card". On the card form, fill "Credit card number" with
  {{card_number}}, "MM/YY" with {{card_expiry}} (or separate month/year fields if shown), "CVV" with {{card_cvv}},
  leave the country dropdown ("United States") unchanged, fill "ZIP code" with {{zip_code}}, and click "Confirm".
  If no "Confirm your age" page appears, do NOT look for or click any credit card option — continue normally.
- Welcome / Get started screen: if a welcome/terms screen appears with a blue "Continue" button at the bottom,
  click "Continue" to enter the main app/home page.
- Tick required terms/privacy boxes. Leave marketing/newsletter boxes unticked.
- Waitlist: if the page mentions "waitlist" or "wait list" (e.g. you are on the waitlist / joined waitlist),
  immediately return fail with reason "Stopped: waitlist page shown." Do NOT continue.
- CAPTCHA or "verify you are human": fail and say so. Never try to solve or bypass it.
- Email already registered: fail and say so.
- Referral / invite code redemption: IF referral_code is present in KNOWN DATA, do NOT return done on
  the welcome or home page yet. After clicking "Continue" into the home/chat page, complete these exact steps:
  1. Click the 2-line horizontal menu icon ("=") at the BOTTOM-LEFT corner of the screen (directly below the
     download icon; never the top-left Chats menu). If the "=" icon is not listed, press "Control+," to open Settings.
  2. In the popup menu (Keyboard shortcuts, Download apps, Report an issue, Settings), click "Settings".
  3. Inside the Settings modal, click "Redeem invite code" (right above "Language").
  4. In the "Redeem a code" modal (6 split one-character boxes), ALWAYS use "type" (key by key, NEVER "fill")
     on the FIRST box with {{referral_code}}, then click the blue "Confirm" button.
  5. Wait for the confirmation/result page after clicking "Confirm" to load, then return done (the final
     screenshot of that page will be sent to the user).
- done as soon as the account clearly exists (dashboard/home screen) — UNLESS referral_code is in KNOWN DATA,
  in which case click through the welcome screen, redeem {{referral_code}}, confirm it, wait for the result
  page to appear, and THEN return done. Optional onboarding questions are not needed.
- Questions and reasons are short, professional English sentences.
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
                 headless: bool = True, use_recipes: bool = True, max_steps: int = 40,
                 timezone_id: str | None = None, notify_photo: PhotoFn | None = None):
        self.pw, self.think, self.ask, self.progress = pw, think, ask, progress
        self.url, self.notes, self.hint = url, notes, hint_image
        self.proxy, self.headless, self.timezone_id = proxy, headless, timezone_id
        self.use_recipes, self.max_steps = use_recipes, max_steps
        self.data = {"email": email}
        for k, v in (data or {}).items():
            self.data[pf.norm_key(k)] = v
        pf.derive(self.data)
        self.history: list[str] = []
        self.steps: list[dict] = []
        self.page = None
        self._tried_card_keys: set[str] = set()
        self.notify_photo = notify_photo

    # ------------------------------------------------------------ data

    async def _ask_key(self, key: str, question: str | None = None):
        key = pf.norm_key(key)
        secret = key in pf.SECRET_KEYS
        q = pf.question_for(key, question)
        for _ in range(3):
            answer = (await self.ask(q, secret)).strip()
            if key == "dob" and not pf.parse_dob(answer):
                q = "That date was not recognized.\n" + pf.EXAMPLES["dob"]
                continue
            if key == "card_expiry" and not pf.parse_card_expiry(answer):
                q = "That expiry date was not recognized.\n" + pf.EXAMPLES["card_expiry"]
                continue
            self.data[key] = answer
            pf.derive(self.data)
            return
        raise RuntimeError(f"A valid {key.replace('_', ' ')} was not provided")

    async def _value(self, template: str) -> str:
        template = str(template or "")
        for raw in PLACEHOLDER.findall(template):
            k = pf.norm_key(raw)
            if k in self.data:
                continue
            if k.startswith("dob"):
                await self._ask_key("dob")
            elif k.startswith("card_exp"):
                await self._ask_key("card_expiry")
            elif k == "name" and not self.data.get("first_name"):
                await self._ask_key("first_name")
                await self._ask_key("last_name")
            else:
                await self._ask_key(k)
            if k not in self.data:
                raise ValueError(f"unknown placeholder {{{{{raw}}}}}")
        return PLACEHOLDER.sub(lambda m: self.data[pf.norm_key(m.group(1))], template)

    def _known_data(self) -> str:
        out = []
        for k in sorted(self.data):
            if k.startswith("dob_") or k.startswith("card_exp"):
                continue
            out.append(f"{k}=(provided)" if k in pf.SECRET_KEYS else f"{k}={self.data[k]}")
        if "dob" in self.data:
            out.append("dob_* placeholders available")
        if "card_expiry" in self.data:
            out.append("card_expiry/card_exp_* placeholders available")
        return ", ".join(out)

    async def _auto_advanced(self, before: str) -> bool:
        """Many sites submit by themselves once the code is typed. Wait up to 5s to see."""
        for _ in range(10):
            await asyncio.sleep(0.5)
            if await br.page_signature(self.page) != before:
                await br.settle(self.page)
                return True
        return False

    async def _shot(self) -> bytes | None:
        try:
            return await self.page.screenshot(type="jpeg", quality=70)
        except Exception:  # noqa: BLE001
            return None

    def _track_new_tabs(self, page):
        def on_page(p):
            self.page = p
        page.context.on("page", on_page)

    # ------------------------------------------------------------ waitlist detection

    @staticmethod
    def _is_waitlist_text(*texts: str) -> bool:
        return any(WAITLIST_RE.search(str(t or "")) for t in texts)

    async def _page_is_waitlist(self) -> bool:
        try:
            url = getattr(self.page, "url", "") or ""
            if self._is_waitlist_text(url):
                return True
            if hasattr(self.page, "inner_text"):
                body = await self.page.inner_text("body", timeout=1500)
                if self._is_waitlist_text(body):
                    return True
        except Exception:  # noqa: BLE001
            pass
        return False

    # ------------------------------------------------------------ backup card failover

    @staticmethod
    def _is_card_input_step(st: dict) -> bool:
        if st.get("action") not in ("fill", "type", "select"):
            return False
        keys = {pf.norm_key(k) for k in PLACEHOLDER.findall(str(st.get("value", "")))}
        return bool(keys) and keys <= OPTIONAL_CARD_KEYS

    def _current_card_dict(self) -> dict:
        return {k: self.data[k] for k in ("card_number", "card_expiry", "card_cvv", "zip_code") if self.data.get(k)}

    def _apply_card(self, card: dict) -> None:
        for k in list(OPTIONAL_CARD_KEYS):
            self.data.pop(k, None)
        for k in ("card_number", "card_expiry", "card_cvv", "zip_code"):
            if card.get(k):
                self.data[k] = card[k]
        pf.derive(self.data)

    async def _card_inputs_visible(self) -> bool:
        for sel in (
            'input[placeholder*="card" i]',
            'input[placeholder*="CVV" i]',
            'input[placeholder*="MM/YY" i]',
            'input[name*="card" i]',
        ):
            try:
                if await self.page.locator(sel).first.is_visible(timeout=400):
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    async def _wait_card_confirm_failed(self, before_sig: str, before_url: str) -> bool:
        """After clicking Confirm on a card form, wait up to ~12s. Return True ONLY if card failed."""
        for _ in range(15):
            await asyncio.sleep(0.8)
            try:
                body = await self.page.inner_text("body", timeout=1500) if hasattr(self.page, "inner_text") else ""
            except Exception:  # noqa: BLE001
                body = ""
            if CARD_SUCCESS_RE.search(body or ""):
                # Wait briefly for the post-payment redirect (e.g. to "Get started...") before next step
                for _ in range(8):
                    await asyncio.sleep(0.6)
                    if not await self._card_inputs_visible():
                        break
                await br.settle(self.page)
                return False
            if CARD_ERROR_RE.search(body or ""):
                return True
            still_on_card = await self._card_inputs_visible()
            if not still_on_card:
                cur_url = getattr(self.page, "url", "") or ""
                if cur_url != before_url or await br.page_signature(self.page) != before_sig:
                    await br.settle(self.page)
                    return False
        try:
            body = await self.page.inner_text("body", timeout=1500) if hasattr(self.page, "inner_text") else ""
            if CARD_SUCCESS_RE.search(body or ""):
                await br.settle(self.page)
                return False
        except Exception:  # noqa: BLE001
            pass
        return await self._card_inputs_visible()

    async def _click_card_confirm(self, confirm_locator: dict | None) -> None:
        specs = ([confirm_locator] if confirm_locator else []) + [
            {"tag": "button", "text": "Confirm"},
            {"tag": "button", "text": "Continue"},
            {"tag": "button", "text": "Submit"},
            {"css": 'button[type="submit"]'},
        ]
        for spec in specs:
            try:
                btn = await br.resolve(self.page, spec, timeout=2500)
                await br.do_action(self.page, "click", btn)
                return
            except Exception:  # noqa: BLE001
                continue
        raise RuntimeError("Could not find the Confirm button on the credit card page")

    async def _send_card_shot(self, caption: str) -> None:
        if not self.notify_photo:
            return
        shot = await self._shot()
        if shot:
            try:
                await self.notify_photo(shot, caption)
            except Exception:  # noqa: BLE001
                pass

    async def _page_too_many_attempts(self) -> bool:
        try:
            body = await self.page.inner_text("body", timeout=1500) if hasattr(self.page, "inner_text") else ""
            return bool(TOO_MANY_ATTEMPTS_RE.search(body or ""))
        except Exception:  # noqa: BLE001
            return False

    async def _dismiss_card_error_modal(self) -> None:
        """Close any popup modal (e.g. 'Couldn't verify card info' with 'OK' button) blocking the card form."""
        for spec in (
            {"tag": "button", "text": "OK"},
            {"role": "button", "text": "OK"},
            {"tag": "button", "text": "Ok"},
            {"tag": "button", "text": "Close"},
            {"css": 'button[aria-label*="close" i]'},
        ):
            try:
                btn = await br.resolve(self.page, spec, timeout=1200)
                await br.do_action(self.page, "click", btn)
                await asyncio.sleep(0.6)
                return
            except Exception:  # noqa: BLE001
                continue
        try:
            await self.page.keyboard.press("Escape")
            await asyncio.sleep(0.4)
        except Exception:  # noqa: BLE001
            pass

    async def _clear_and_fill(self, loc, value: str, action: str = "fill") -> None:
        """Reliably clear an existing input (formatted card/expiry/CVV/ZIP) and enter the new value."""
        try:
            await loc.click(timeout=3000)
            await loc.press("Control+a", timeout=1500)
            await loc.press("Backspace", timeout=1500)
        except Exception:  # noqa: BLE001
            pass
        await br.do_action(self.page, action, loc, value)

    async def _refill_card_fields(self, card_steps: list[dict]) -> bool:
        """Clear and refill card number, expiry, CVV, and ZIP code. Returns True only if card number was filled."""
        filled_keys: set[str] = set()
        # First try recorded step locators
        for cst in card_steps:
            tpl = str(cst.get("value", ""))
            keys = {pf.norm_key(k) for k in PLACEHOLDER.findall(tpl)}
            try:
                val = await self._value(tpl)
                loc = await br.resolve(self.page, cst["locator"], timeout=3500)
                await self._clear_and_fill(loc, val, cst.get("action", "fill"))
                filled_keys |= keys
            except (asyncio.CancelledError, _WaitlistStop, _CardExhausted):
                raise
            except Exception:  # noqa: BLE001
                continue

        # Fallback by standard placeholder for any missing card field (number, MM/YY, CVV, ZIP)
        fallbacks = [
            ("card_number", "{{card_number}}", [
                {"placeholder": "Credit card number"},
                {"css": 'input[placeholder*="card" i]'},
            ]),
            ("card_expiry", "{{card_expiry}}", [
                {"placeholder": "MM/YY"},
                {"css": 'input[placeholder*="MM/YY" i]'},
                {"css": 'input[placeholder*="exp" i]'},
            ]),
            ("card_cvv", "{{card_cvv}}", [
                {"placeholder": "CVV"},
                {"css": 'input[placeholder*="CVV" i]'},
                {"css": 'input[placeholder*="CVC" i]'},
            ]),
            ("zip_code", "{{zip_code}}", [
                {"placeholder": "ZIP code"},
                {"css": 'input[placeholder*="ZIP" i]'},
                {"css": 'input[placeholder*="postal" i]'},
            ]),
        ]
        for key, tpl, specs in fallbacks:
            if key in filled_keys or not self.data.get(key):
                continue
            for spec in specs:
                try:
                    loc = await br.resolve(self.page, spec, timeout=2000)
                    await self._clear_and_fill(loc, await self._value(tpl), "fill")
                    filled_keys.add(key)
                    break
                except (asyncio.CancelledError, _WaitlistStop, _CardExhausted):
                    raise
                except Exception:  # noqa: BLE001
                    continue
        return "card_number" in filled_keys

    async def _try_backup_cards(self, card_steps: list[dict], confirm_locator: dict | None) -> bool:
        """Send instant screenshot on each card failure, cap at 3 cards/run, and 10-day cooldown failed cards."""
        attempt = 0
        while True:
            attempt += 1
            cur = self._current_card_dict()
            cur_k = store.card_key(cur)
            cur_mask = pf.mask_card(cur.get("card_number", "")) or "current card"
            if cur_k:
                self._tried_card_keys.add(cur_k)

            # Check if the site hit a "too many attempts" account limit before burning more cards
            if await self._page_too_many_attempts():
                await self._send_card_shot(
                    f"⛔ Card #{attempt} ({cur_mask}): Too many attempts on this account — stopping to protect remaining cards."
                )
                await self.progress(
                    f"⛔ Too many card attempts on this account ({cur_mask}) — stopped to protect remaining cards."
                )
                raise _CardExhausted("Stopped: too many card attempts on this account.")

            # Put this failed card on 10-day cooldown (keeping it saved in pool)
            store.set_card_cooldown(cur, store.CARD_COOLDOWN_SECONDS)

            # Send instant screenshot for each of the first 3 failed cards so user sees the exact reason
            if attempt >= MAX_CARD_ATTEMPTS_PER_RUN:
                await self._send_card_shot(
                    f"💳 Card #{attempt}/{MAX_CARD_ATTEMPTS_PER_RUN} ({cur_mask}) failed → 10-day cooldown. "
                    f"Stopped to protect remaining backup cards."
                )
                await self.progress(
                    f"⛔ Card #{attempt} ({cur_mask}) failed (10-day cooldown). "
                    f"Reached max {MAX_CARD_ATTEMPTS_PER_RUN} card attempts for this account — stopping."
                )
                raise _CardExhausted(
                    f"Stopped after {MAX_CARD_ATTEMPTS_PER_RUN} failed cards on this account (remaining backup cards kept safe)."
                )

            await self._send_card_shot(
                f"💳 Card #{attempt}/{MAX_CARD_ATTEMPTS_PER_RUN} ({cur_mask}) failed → 10-day cooldown. Trying next backup card…"
            )

            nxt = store.get_available_card(exclude_keys=self._tried_card_keys)
            if not nxt:
                await self.progress(
                    f"⛔ Card {cur_mask} failed (placed on 10-day cooldown). No backup cards available."
                )
                raise _CardExhausted(
                    f"Stopped: card {cur_mask} failed (10-day cooldown) and no backup cards are available."
                )
            store.set("last_card", nxt)
            nxt_mask = pf.mask_card(nxt.get("card_number", "")) or "backup card"
            await self.progress(
                f"💳 Card #{attempt} ({cur_mask}) failed → 10-day cooldown. Switching to backup card {nxt_mask}…"
            )
            # 1) Dismiss the error popup modal (e.g. "Couldn't verify card info" -> click OK) BEFORE touching inputs!
            await self._dismiss_card_error_modal()

            # 2) Apply backup card data and clear+fill ALL 4 fields (number, expiry, CVV, ZIP)
            self._apply_card(nxt)
            self.history.append(f"(card failover) {cur_mask} -> 10d cooldown; trying backup {nxt_mask}")
            filled_ok = await self._refill_card_fields(card_steps)
            if not filled_ok:
                await self.progress(
                    f"⚠️ Could not refill card form for backup {nxt_mask} — stopping without penalizing backup card."
                )
                raise _CardExhausted(
                    f"Stopped: could not refill card fields for backup {nxt_mask} (backup card kept ready)."
                )
            before_sig = await br.page_signature(self.page)
            before_url = getattr(self.page, "url", "") or ""
            await self._click_card_confirm(confirm_locator)
            if not await self._wait_card_confirm_failed(before_sig, before_url):
                await self.progress(f"✅ Backup card {nxt_mask} accepted!")
                self.history.append(f"(card failover) backup {nxt_mask} accepted")
                return True

    # ------------------------------------------------------------ recipe replay

    @staticmethod
    def _is_optional_name_step(st: dict) -> bool:
        if st.get("action") not in ("fill", "type", "select"):
            return False
        keys = {pf.norm_key(k) for k in PLACEHOLDER.findall(str(st.get("value", "")))}
        return bool(keys) and keys <= OPTIONAL_NAME_KEYS

    @staticmethod
    def _is_optional_card_step(st: dict) -> bool:
        a = st.get("action")
        if a in ("fill", "type", "select"):
            keys = {pf.norm_key(k) for k in PLACEHOLDER.findall(str(st.get("value", "")))}
            return bool(keys) and keys <= OPTIONAL_CARD_KEYS
        if a == "click":
            txt = f"{st.get('desc', '')} {(st.get('locator') or {}).get('text', '')}".lower()
            return "credit card" in txt
        return False

    @staticmethod
    def _is_generic_submit_click(st: dict) -> bool:
        if st.get("action") != "click":
            return False
        generic = {"continue", "next", "submit", "confirm", "ok", "done", "save", "sign up", "create account", "verify"}
        desc = str(st.get("desc") or "").strip().lower()
        loc_text = str((st.get("locator") or {}).get("text") or "").strip().lower()
        return desc in generic or loc_text in generic

    @classmethod
    def _clean_steps(cls, steps: list[dict]) -> list[dict]:
        """Remove repeated retry loops, duplicate fills, and trailing waits/scrolls."""
        cleaned: list[dict] = []
        for raw_st in steps:
            st = {k: v for k, v in raw_st.items() if not k.startswith("_")}
            a = st.get("action")
            if a == "wait":
                continue
            # Deduplicate repeated ask_user for the same key
            if a == "ask_user":
                if any(x.get("action") == "ask_user" and x.get("key") == st.get("key") for x in cleaned):
                    continue
                cleaned.append(st)
                continue
            # Collapse short click-only retry loops (never slice across ask_user or form inputs)
            if a == "click" and st.get("locator") and not cls._is_generic_submit_click(st):
                win_start = max(0, len(cleaned) - 6)
                dup_idx = next(
                    (idx for idx in range(win_start, len(cleaned))
                     if cleaned[idx].get("action") == "click"
                     and cleaned[idx].get("locator") == st["locator"]),
                    None,
                )
                if dup_idx is not None:
                    has_form_progress = any(
                        x.get("action") in ("ask_user", "fill", "type", "select")
                        for x in cleaned[dup_idx:]
                    )
                    if not has_form_progress:
                        cleaned = cleaned[:dup_idx]
            # If the same input locator was filled again before any page-changing click, keep the latest fill
            if a in ("fill", "type", "select") and st.get("locator"):
                replaced = False
                for idx in range(len(cleaned) - 1, -1, -1):
                    prev = cleaned[idx]
                    if prev.get("action") in ("click", "goto", "press"):
                        break
                    if prev.get("action") in ("fill", "type", "select") and prev.get("locator") == st["locator"]:
                        cleaned[idx] = st
                        replaced = True
                        break
                if replaced:
                    continue
            # Deduplicate back-to-back identical clicks on the exact same locator
            if a == "click" and cleaned and cleaned[-1].get("action") == "click" and cleaned[-1].get("locator") == st.get("locator"):
                continue
            cleaned.append(st)
        while cleaned and cleaned[-1].get("action") in ("scroll", "wait"):
            cleaned.pop()
        return cleaned

    async def _try_deferred_names(self, deferred: list[dict], submit_locator: dict | None) -> bool:
        """If skipped name fields appear on a later page, fill them and click Continue without AI."""
        if not deferred:
            return False
        try:
            first_loc = await br.resolve(self.page, deferred[0]["locator"], timeout=2000)
        except Exception:  # noqa: BLE001
            return False
        await self.progress("📚 Filling name fields on this page from recipe")
        for idx, dst in enumerate(deferred):
            try:
                loc = first_loc if idx == 0 else await br.resolve(self.page, dst["locator"], timeout=2000)
                await br.do_action(self.page, dst["action"], loc, await self._value(dst.get("value", "")))
                self.history.append(f"(recipe) deferred {dst['action']} {dst.get('desc', '')} -> ok")
            except (asyncio.CancelledError, _WaitlistStop, _CardExhausted):
                raise
            except Exception:  # noqa: BLE001
                continue
        clicked = False
        if submit_locator:
            try:
                btn = await br.resolve(self.page, submit_locator, timeout=2000)
                await br.do_action(self.page, "click", btn)
                clicked = True
            except Exception:  # noqa: BLE001
                pass
        if not clicked:
            for spec in (
                {"tag": "button", "text": "Confirm"},
                {"tag": "button", "text": "Continue"},
                {"tag": "button", "text": "Next"},
                {"tag": "button", "text": "Submit"},
                {"css": 'button[type="submit"]'},
            ):
                try:
                    btn = await br.resolve(self.page, spec, timeout=1200)
                    await br.do_action(self.page, "click", btn)
                    clicked = True
                    break
                except Exception:  # noqa: BLE001
                    continue
        if clicked:
            self.history.append("(recipe) clicked Continue after deferred name fields -> ok")
        return True

    async def _switch_variant(self, variants: list[list[dict]], cur_idx: int,
                              step_pos: int, done_sigs: set[str]) -> tuple[int, int] | None:
        """Look for another saved variant whose next step matches a visible element on the current page."""
        for v_idx, v_steps in enumerate(variants):
            if v_idx == cur_idx:
                continue
            # Scan from near the current progress point first, then earlier/later steps
            search_start = max(0, min(step_pos, len(v_steps) - 1) - 1)
            for k in range(search_start, len(v_steps)):
                cand = v_steps[k]
                if cand.get("action") not in ELEMENT_ACTIONS or not cand.get("locator"):
                    continue
                sig = f"{cand.get('action')}|{cand.get('locator')}|{cand.get('value', '')}"
                if sig in done_sigs:
                    continue
                try:
                    await br.resolve(self.page, cand["locator"], timeout=1200)
                    return v_idx, k
                except Exception:  # noqa: BLE001
                    break   # only check the next unexecuted step of each variant
        return None

    async def _replay(self, recipe: dict) -> bool:
        raw_variants = [v["steps"] for v in (recipe.get("variants") or []) if v.get("steps")]
        if not raw_variants and recipe.get("steps"):
            raw_variants = [recipe["steps"]]
        if not raw_variants:
            return False
        # Try most recently successful variant first, with all older working variants ready as fallbacks
        variants = list(reversed(raw_variants))
        cur_idx = 0
        steps = variants[cur_idx]
        step_pos = 0
        await self.progress(
            f"📚 Saved recipe found ({len(variants)} flow{'s' if len(variants) != 1 else ''}, "
            f"{len(steps)} steps). Running without AI."
        )
        misses, skip_click = 0, False
        deferred_names: list[dict] = []
        only_skipped_names = False
        skip_card_section = False
        entered_card_page = False
        done_sigs: set[str] = set()
        card_steps_on_page: list[dict] = []

        while step_pos < len(steps):
            st = steps[step_pos]
            i = step_pos + 1
            a = st["action"]
            skip_this = skip_click and a == "click"
            skip_click = False          # only the step right after the code can be skipped
            is_opt_name = self._is_optional_name_step(st)
            is_opt_card = self._is_optional_card_step(st)

            if skip_card_section:
                if is_opt_card:
                    self.history.append(f"(recipe) skipped optional card step '{st.get('desc', '')}'")
                    step_pos += 1
                    continue
                if a == "click":
                    self.history.append(f"(recipe) skipped '{st.get('desc', 'click')}' for absent card page")
                    skip_card_section = False
                    step_pos += 1
                    continue
                skip_card_section = False

            if a == "click" and only_skipped_names:
                self.history.append(f"(recipe) skipped '{st.get('desc', 'click')}' for absent name page")
                only_skipped_names = False
                step_pos += 1
                continue

            try:
                if a == "ask_user":
                    if pf.norm_key(st["key"]) not in self.data:
                        await self._ask_key(st["key"], st.get("question"))
                elif a in ELEMENT_ACTIONS:
                    if skip_this:
                        self.history.append("(recipe) skipped Continue: the site advanced after the code")
                        step_pos += 1
                        continue
                    await self.progress(f"📚 Recipe step {i}/{len(steps)}: {st.get('desc', a)}")
                    is_slow = sys.platform.startswith("linux")
                    is_card_choice = is_opt_card and a == "click"
                    if is_card_choice:
                        # Wait patiently for "Use a credit card" to load (up to 10s PC / 16s Phone),
                        # but exit early ONLY if the Welcome "Continue" screen appeared instead!
                        loc = None
                        deadline = time.monotonic() + (16.0 if is_slow else 10.0)
                        while time.monotonic() < deadline:
                            try:
                                loc = await br.resolve(self.page, st["locator"], timeout=1000)
                                break
                            except Exception:  # noqa: BLE001
                                pass
                            # Check if the site genuinely skipped age verification and went straight to Welcome/Home
                            try:
                                body_txt = (await self.page.inner_text("body", timeout=800)).lower()
                                if "use a credit card" not in body_txt and (
                                    "get started" in body_txt or "redeem invite code" in body_txt
                                ):
                                    break
                            except Exception:  # noqa: BLE001
                                pass
                        if loc is None:
                            raise TimeoutError("Use a credit card did not appear on this run")
                    elif is_opt_name:
                        timeout = 4000 if is_slow else 2500
                        loc = await br.resolve(self.page, st["locator"], timeout=timeout)
                    elif is_opt_card and not entered_card_page:
                        timeout = 8000 if is_slow else 5000
                        loc = await br.resolve(self.page, st["locator"], timeout=timeout)
                    else:
                        timeout = 20000 if is_slow else 12000
                        loc = await br.resolve(self.page, st["locator"], timeout=timeout)
                    before = await br.page_signature(self.page)
                    before_url = getattr(self.page, "url", "") or ""
                    await br.do_action(self.page, a, loc, await self._value(st.get("value", "")))
                    only_skipped_names = False
                    if is_opt_card and a == "click":
                        entered_card_page = True
                    done_sigs.add(f"{a}|{st.get('locator')}|{st.get('value', '')}")
                    if self._is_card_input_step(st):
                        card_steps_on_page = [x for x in card_steps_on_page if x.get("locator") != st.get("locator")]
                        card_steps_on_page.append(st)
                    if "{{code}}" in str(st.get("value", "")).replace(" ", ""):
                        skip_click = await self._auto_advanced(before)
                        if skip_click and await self._page_is_waitlist():
                            raise _WaitlistStop()
                    if a == "click":
                        if card_steps_on_page:
                            if await self._wait_card_confirm_failed(before, before_url):
                                await self._try_backup_cards(card_steps_on_page, st.get("locator"))
                            card_steps_on_page.clear()
                        if await self._page_is_waitlist():
                            raise _WaitlistStop()
                        if deferred_names:
                            if await self._try_deferred_names(deferred_names, st.get("locator")):
                                deferred_names.clear()
                                if await self._page_is_waitlist():
                                    raise _WaitlistStop()
                else:
                    await br.do_action(self.page, a, None, await self._value(st.get("value", "")),
                                       st.get("seconds", 0))
                self.steps.append(st)
                self.history.append(f"(recipe) {a} {st.get('desc', '')} -> ok")
                misses = 0
                step_pos += 1
            except (asyncio.CancelledError, _WaitlistStop):
                raise
            except Exception as e:  # noqa: BLE001
                # 1. Try switching to another saved working variant that matches this page!
                if len(variants) > 1:
                    alt = await self._switch_variant(variants, cur_idx, step_pos, done_sigs)
                    if alt is not None:
                        cur_idx, step_pos = alt
                        steps = variants[cur_idx]
                        deferred_names.clear()
                        only_skipped_names = False
                        skip_card_section = False
                        await self.progress(f"🔀 Switched to saved flow {cur_idx + 1} (step {step_pos + 1}/{len(steps)})")
                        self.history.append(f"(recipe) switched to saved variant {cur_idx + 1} at step {step_pos + 1}")
                        continue
                # 2. Optional name / card fallbacks
                if is_opt_name:
                    deferred_names.append(st)
                    only_skipped_names = True
                    self.history.append(f"(recipe) skipped absent name field '{st.get('desc', '')}'")
                    step_pos += 1
                    continue
                if is_opt_card and not entered_card_page:
                    skip_card_section = True
                    self.history.append(f"(recipe) skipped absent card step '{st.get('desc', '')}'")
                    step_pos += 1
                    continue
                # 3. A click that isn't there (e.g. a cookie banner that didn't show) can be skipped once,
                #    but never skip critical referral/settings/confirm clicks.
                desc_low = f"{st.get('desc', '')} {(st.get('locator') or {}).get('text', '')}".lower()
                is_critical_click = any(k in desc_low for k in ("setting", "redeem", "invite", "confirm"))
                if a == "click" and not is_critical_click and misses == 0 and i < len(steps):
                    misses += 1
                    self.history.append(f"(recipe) skipped missing click '{st.get('desc', '')}'")
                    step_pos += 1
                    continue
                await self.progress(f"⚠️ Recipe step {i} did not match. Continuing with AI.")
                self.history.append(f"(recipe step {i} failed: {str(e)[:120]}; continue with AI)")
                return False
        return True

    # ------------------------------------------------------------ AI loop

    def _prompt(self, snap: dict, step: int) -> str:
        hist = "\n".join(self.history[-20:]) or "(nothing yet)"
        elements = "\n".join(br.element_line(e) for e in snap["elements"]) or "(no interactive elements)"
        guide = store.guide_for(domain_of(self.url))
        return (
            f"GOAL: sign up for a new account at {self.url} using {{{{email}}}}.\n"
            + (f"SITE GUIDE (known sign up flow for this site, follow it):\n{guide}\n" if guide else "")
            + f"USER NOTES: {self.notes or '(none)'}\n"
            f"KNOWN DATA: {self._known_data()}\n"
            f"TURN {step} of {self.max_steps}\n\n"
            f"HISTORY:\n{hist}\n\n"
            f"URL: {snap['url']}\nTITLE: {snap['title']}\n\n"
            f"PAGE TEXT (excerpt):\n{snap['text']}\n\n"
            f"ELEMENTS:\n{elements}\n"
        )

    @staticmethod
    def _describe(el: dict | None) -> str:
        if not el:
            return ""
        return (el.get("label") or el.get("placeholder") or el.get("aria") or el.get("text")
                or el.get("name") or el.get("type") or el["tag"])[:40]

    async def _ai_loop(self) -> Result:
        failed_turns = 0
        ai_card_steps: list[dict] = []
        for step in range(1, self.max_steps + 1):
            snap = await br.snapshot(self.page)
            if self._is_waitlist_text(snap.get("text", ""), snap.get("title", ""), snap.get("url", "")):
                await self.progress("⛔ Waitlist detected — stopping immediately.")
                return await self._finish(False, "Stopped: waitlist page shown.")
            shot = await self._shot()
            parts = [text_part(self._prompt(snap, step))]
            if shot:
                parts += [text_part("Current screenshot:"), image_part(shot)]
            if self.hint and step <= 3:
                parts += [text_part("Reference screenshot sent by the user (hint):"),
                          image_part(self.hint)]

            decision = await self.think(SYSTEM, parts)
            actions = decision.get("actions")
            if not isinstance(actions, list):
                actions = [decision] if decision.get("action") else []
            actions = [a for a in actions if isinstance(a, dict)][:MAX_BATCH]
            if not actions:
                self.history.append(f"T{step}. (no action returned)")
                failed_turns += 1
                if failed_turns >= 4:
                    return await self._finish(False, "Stopped: the AI returned no usable actions.")
                continue

            start_sig = await br.page_signature(self.page)
            start_url = self.page.url
            turn_errors, labels, asked = 0, [], False
            turn_steps: list[dict] = []

            for n, act in enumerate(actions, 1):
                action = str(act.get("action", "")).lower().strip()
                el = next((e for e in snap["elements"] if str(e["id"]) == str(act.get("id"))), None)
                what = self._describe(el)
                label = ACTION_LABEL.get(action, action) + (f" ({what})" if what else "")

                if action in ("done", "fail"):
                    labels.append(label)
                    await self.progress(f"🤖 Step {step}: " + ", ".join(labels))
                    if action == "done":
                        return await self._finish(True, act.get("reason") or "Account created.")
                    return await self._finish(False, act.get("reason") or "The AI could not complete the sign up.")
                if action == "ask_user":
                    labels.append(label)
                    await self.progress(f"🤖 Step {step}: " + ", ".join(labels))
                    asked = True
                    key = pf.norm_key(act.get("key") or "answer")
                    await self._ask_key(key, act.get("question"))
                    turn_steps.append({"action": "ask_user", "key": key, "question": act.get("question")})
                    self.history.append(f"T{step}.{n} ask_user key={key} -> user answered")
                    break

                if self.page.url != start_url:
                    self.history.append(f"T{step}.{n} skipped remaining actions: a new page loaded")
                    break
                labels.append(label)

                template = str(act.get("value") or "")
                try:
                    if action in ELEMENT_ACTIONS:
                        if not el:
                            raise ValueError(f"element {act.get('id')} is not in the list")
                        loc = br.by_agent_id(self.page, el["id"])
                        before = await br.page_signature(self.page)
                        before_url = self.page.url
                        await br.do_action(self.page, action, loc, await self._value(template))
                        after = await br.page_signature(self.page)
                        changed = (after != before) or (self.page.url != before_url)
                        rec_step = {"action": action, "locator": br.locator_spec(el),
                                    "value": template, "desc": what, "_changed": changed}
                        turn_steps.append(rec_step)
                        if self._is_card_input_step(rec_step):
                            ai_card_steps = [x for x in ai_card_steps if x.get("locator") != rec_step["locator"]]
                            ai_card_steps.append({k: v for k, v in rec_step.items() if not k.startswith("_")})
                        if action == "click" and ai_card_steps:
                            if await self._wait_card_confirm_failed(before, before_url):
                                await self._try_backup_cards(ai_card_steps, rec_step["locator"])
                                rec_step["_changed"] = True
                            ai_card_steps.clear()
                        if "{{code}}" in template.replace(" ", "") and await self._auto_advanced(before):
                            self.history.append(f"T{step}.{n} {action} code -> ok, the site continued "
                                                "automatically (no Continue click needed)")
                            break
                    elif action in PAGE_ACTIONS:
                        before = await br.page_signature(self.page)
                        before_url = self.page.url
                        await br.do_action(self.page, action, None, await self._value(template),
                                           act.get("seconds", 0))
                        if action != "wait":
                            after = await br.page_signature(self.page)
                            changed = (after != before) or (self.page.url != before_url)
                            turn_steps.append({"action": action, "value": template, "_changed": changed})
                    else:
                        raise ValueError(f"unknown action '{action}'")
                    self.history.append(f"T{step}.{n} {action} [{act.get('id', '')}] '{what}' "
                                        f"value='{template}' -> ok")
                except asyncio.CancelledError:
                    raise
                except _CardExhausted as ce:
                    return await self._finish(False, str(ce))
                except Exception as e:  # noqa: BLE001
                    turn_errors += 1
                    self.history.append(f"T{step}.{n} {action} [{act.get('id', '')}] '{what}' "
                                        f"value='{template}' -> ERROR {str(e)[:160]}")
                    break   # later actions in this turn depended on this one

            if not asked:
                await self.progress(f"🤖 Step {step}: " + ", ".join(labels) + (" ⚠️" if turn_errors else ""))
            await br.settle(self.page)
            end_sig = await br.page_signature(self.page)
            page_changed = (end_sig != start_sig) or (self.page.url != start_url)
            if not asked and not turn_errors and not page_changed:
                self.history.append(f"T{step} result: page did not change")

            # Only record effective steps in the recipe: drop wrong/no-op clicks that did not change the page.
            for st in turn_steps:
                a = st.get("action")
                if a in ("click", "press", "scroll") and not page_changed and not st.get("_changed"):
                    continue
                self.steps.append({k: v for k, v in st.items() if not k.startswith("_")})
            failed_turns = failed_turns + 1 if turn_errors else 0
            if failed_turns >= 8:
                return await self._finish(False, "Stopped after several consecutive failed actions.")
        return await self._finish(False, f"Stopped: not finished within {self.max_steps} steps.")

    async def _finish(self, ok: bool, message: str, *, save_recipe: bool = True) -> Result:
        shot = await self._shot()
        saved = False
        clean = self._clean_steps(self.steps)
        if ok and save_recipe and self.use_recipes and clean:
            store.add_recipe_variant(domain_of(self.url), self.url, clean)
            saved = True
        return Result(ok, message, shot, saved, steps_taken=len(self.history),
                      data_keys=sorted(self.data.keys()))

    # ------------------------------------------------------------ entry point

    async def run(self) -> Result:
        browser = await br.launch(self.pw, self.proxy, self.headless)
        try:
            self.page = await br.new_page(browser, timezone_id=self.timezone_id)
            self._track_new_tabs(self.page)
            await self.progress("🌐 Opening the site in a fresh browser")
            await br.open_url(self.page, self.url)

            used_recipe = False
            recipe = store.load_recipe(domain_of(self.url)) if self.use_recipes else None
            if recipe:
                used_recipe = True
                try:
                    replayed_ok = await self._replay(recipe)
                except _WaitlistStop:
                    await self.progress("⛔ Waitlist detected — stopping immediately.")
                    res = await self._finish(False, "Stopped: waitlist page shown.")
                    res.used_recipe = True
                    return res
                except _CardExhausted as ce:
                    res = await self._finish(False, str(ce))
                    res.used_recipe = True
                    return res
                if replayed_ok:
                    await br.settle(self.page)
                    await asyncio.sleep(4.5 if sys.platform.startswith("linux") else 2.5)
                    if await self._page_is_waitlist():
                        await self.progress("⛔ Waitlist detected — stopping immediately.")
                        res = await self._finish(False, "Stopped: waitlist page shown.")
                        res.used_recipe = True
                        return res
                    referral_needed = bool(self.data.get("referral_code"))
                    referral_done = any(
                        "{{referral_code}}" in str(s.get("value", "")).replace(" ", "")
                        for s in self.steps
                    )
                    if not referral_needed or referral_done:
                        await self.progress("✅ Recipe completed — capturing final screenshot.")
                        res = await self._finish(True, "Account created (completed from saved recipe).", save_recipe=False)
                        res.used_recipe = True
                        return res
                # otherwise the AI loop confirms the account exists or finishes remaining steps (e.g. referral)
            result = await self._ai_loop()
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