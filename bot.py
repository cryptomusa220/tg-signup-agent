"""Telegram bot: menus, settings and running sign up jobs.

Start with:  python bot.py   (or the start scripts for Windows)
"""
import asyncio
import html
import io
import logging
import os
import platform
import re
import socket
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler

import httpx
from dotenv import load_dotenv
from playwright.async_api import async_playwright
from telegram import (BotCommand, CopyTextButton, InlineKeyboardButton as B,
                      InlineKeyboardMarkup as M, Update)
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import browser as br
import gemini
import store
import imap_otp
import personal_browser as pb
import userdata as pf
from agent import SignupJob, domain_of

load_dotenv(store.BASE_DIR / ".env")
TOKEN = os.getenv("BOT_TOKEN", "").strip()
ALLOWED = {int(x) for x in re.split(r"[,\s]+", os.getenv("ALLOWED_USER_IDS", "")) if x.strip().isdigit()}
HEADLESS = os.getenv("HEADLESS", "true").strip().lower() not in ("0", "false", "no")
VERSION = "5.16"
OWNER_NAME = "—͞Tᴍ Mᴜsᴀ"
OWNER_USERNAME = "tmmusa73"
OWNER_URL = "https://t.me/tmmusa73"
PROXY_CHECK_EVERY = 3600   # seconds between automatic proxy health checks
PROXY_COOLDOWN_SECONDS = int(os.getenv("PROXY_COOLDOWN_SECONDS", str(6 * 3600)) or 6 * 3600)
DEAD_STRIKES = 2   # consecutive multi-retry failed rounds before deleting a proxy as dead
MAX_STEPS = int(os.getenv("MAX_STEPS", "40") or 40)
ANSWER_TIMEOUT = 600  # seconds the bot waits for a code / answer
# Short-lived notices are deleted after this many seconds (0 = never). Sign up results always stay.
AUTO_DELETE = int(os.getenv("AUTO_DELETE_SECONDS", "5") or 0)
INFO_DELETE = max(AUTO_DELETE * 3, 15) if AUTO_DELETE else 0   # test results you need to read

# ---------------------------------------------------------------- logging
store.DATA_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[RotatingFileHandler(store.DATA_DIR / "bot.log", maxBytes=2_000_000,
                                  backupCount=3, encoding="utf-8")]
    + ([logging.StreamHandler(sys.stdout)] if sys.stdout else []),
)
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (ValueError, OSError):
        pass
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CARD_FIELDS = ("card_number", "card_expiry", "card_exp_month", "card_exp_year", "card_cvv", "zip_code")
PROFILE_FIELDS = ("first_name", "last_name", "name", "dob", "password", "username", "phone", "referral_code") + CARD_FIELDS
PROFILE_PROMPT = (
    "👤 <b>Profile Details</b>\n"
    "Most sites ask for these. Send them in this format:\n\n"
    "<code>First name: John\n"
    "Last name: Smith\n"
    "Date of birth: 15/08/1998\n"
    "Password: MyPass@2025</code>\n\n"
    "• Date format: <b>DD/MM/YYYY</b>\n"
    "• Password is optional. If omitted, you will be asked when the site needs it.\n"
    "• Your message is deleted after it is read."
)
ID_PHOTO_PROMPT = (
    "🪪 <b>ID Photo (Optional — Backup Pool)</b>\n"
    "Send an ID photo to add &amp; use for this sign up, or tap <b>Use ready ID photo</b>.\n\n"
    "• Failed photos go on a <b>5-day cooldown</b> and the bot auto-switches to your backup photos (up to 3 tries).\n"
    "• Tap <b>Skip</b> if not needed."
)

CARD_PROMPT = (
    "💳 <b>Virtual / Credit Card Details (Optional)</b>\n"
    "If the site asks to confirm your age with a credit card, send:\n\n"
    "<code>Card number: 4111111111111111\n"
    "Expiry: 08/28\n"
    "CVV: 123\n"
    "ZIP code: 10001</code>\n\n"
    "• Expiry format: <b>MM/YY</b> (or MM/YYYY)\n"
    "• Tap <b>Skip</b> if not needed.\n"
    "• Your message is deleted immediately after it is read."
)
REFERRAL_PROMPT = (
    "🎁 <b>Referral / Invite Code (Optional)</b>\n"
    "Send the referral / invite code to redeem after sign up (just the code, e.g. <code>ABC123</code>).\n\n"
    "• Tap <b>Skip</b> if not needed."
)


def esc(s) -> str:
    return html.escape(str(s or ""))


# ---------------------------------------------------------------- keyboards

def verify_method_active() -> str:
    vm = str(store.get("verify_method") or "id_photo")
    return vm if vm in ("id_photo", "card") else "id_photo"


def _uid_is_admin(uid: int | None) -> bool:
    if uid is None:
        return True
    return uid in ALLOWED


def kb_main(uid: int | None = None):
    auto_d = store.get("auto_saved_details")
    vm = verify_method_active()
    vm_label = "🪪 ID Photo" if vm == "id_photo" else "💳 Virtual Card"
    if not _uid_is_admin(uid):
        return M([
            [B("🚀 New Sign Up", callback_data="su:new")],
            [B(f"⚡ Auto Saved Details: {'On' if auto_d else 'Off'}", callback_data="auto_details:toggle"),
             B(f"🛡 Verify: {vm_label}", callback_data="verify:menu")],
            [B("📧 Backup Emails", callback_data="email:menu"), B("📬 Auto Gmail OTP", callback_data="gmailotp:menu")],
            [B("📁 Saved Accounts", callback_data="acc:menu"), B("📚 Recipes", callback_data="rec:menu")],
        ])
    pending, _, _ = store.get_access_lists()
    admin_label = f"👑 Admin Panel ({len(pending)} pending)" if pending else "👑 Admin Panel"
    return M([
        [B("🚀 New Sign Up", callback_data="su:new")],
        [B(f"⚡ Auto Saved Details: {'On' if auto_d else 'Off'}", callback_data="auto_details:toggle"),
         B("🌐 Proxy / IP", callback_data="proxy:menu")],
        [B("🧰 Account & Data", callback_data="menu:account"), B("⚙️ AI & System", callback_data="menu:system")],
        [B("🔄 Restart Bot", callback_data="sys:restart"), B("🧨 Factory Reset", callback_data="sys:reset")],
        [B("🖥️ My Browser", callback_data="pb:menu"), B(admin_label, callback_data="admin:menu")],
    ])


def kb_account_menu():
    vm = verify_method_active()
    vm_label = "🪪 ID Photo" if vm == "id_photo" else "💳 Virtual Card"
    return M([
        [B(f"🛡 Verify: {vm_label}", callback_data="verify:menu")],
        [B("📧 Backup Emails", callback_data="email:menu"), B("📬 Auto Gmail OTP", callback_data="gmailotp:menu")],
        [B("📁 Saved Accounts", callback_data="acc:menu"), B("📝 Site Guides", callback_data="guide:menu")],
        [B("◀️ Main Menu", callback_data="menu")],
    ])


def kb_system_menu():
    pc_br = br.pc_browser_label(store.get("pc_browser"))
    fresh_prof = store.get("pc_fresh_chrome_profile")
    return M([
        [B("🔑 Gemini API Key", callback_data="key:menu"), B("🤖 Models", callback_data="model:menu")],
        [B("📚 Recipes", callback_data="rec:menu"), B("📊 Status", callback_data="status")],
        [B(f"🌐 PC Browser: {pc_br}", callback_data="sys:pc_browser:cycle"),
         B(f"🧩 New Profile: {'On' if fresh_prof else 'Off'}", callback_data="sys:pc_profile:toggle")],
        [B("❓ Help", callback_data="help")],
        [B("◀️ Main Menu", callback_data="menu")],
    ])


def kb_back():
    return M([[B("◀️ Main Menu", callback_data="menu")]])


def kb_job(use_pb: bool = False):
    if use_pb:
        return M([[B("📺 Live View", callback_data="pb:live"), B("⛔ Cancel Sign Up", callback_data="job:cancel")]])
    return M([[B("⛔ Cancel Sign Up", callback_data="job:cancel")]])


# ---------------------------------------------------------------- helpers

# Chat cleanliness: only one menu and one input prompt are visible at a time, notices
# disappear by themselves, and sign up results stay.
MENU_MSGS: dict[int, list[int]] = {}
PROMPT_MSGS: dict[int, int] = {}
DELETE_TASKS: dict[tuple[int, int], asyncio.Task] = {}


async def _delete_later(bot, chat_id: int, msg_id: int, seconds: int):
    try:
        await asyncio.sleep(seconds)
        await bot.delete_message(chat_id, msg_id)
    except asyncio.CancelledError:
        pass
    except Exception:  # noqa: BLE001 - already deleted or too old
        pass
    finally:
        DELETE_TASKS.pop((chat_id, msg_id), None)


def delete_later(msg, seconds: int | None = None):
    seconds = AUTO_DELETE if seconds is None else seconds
    if msg is None or not seconds:
        return
    key = (msg.chat_id, msg.message_id)
    DELETE_TASKS[key] = asyncio.get_running_loop().create_task(
        _delete_later(msg.get_bot(), msg.chat_id, msg.message_id, seconds))


def keep(chat_id: int, msg_id: int):
    task = DELETE_TASKS.pop((chat_id, msg_id), None)
    if task:
        task.cancel()


async def delete_now(bot, chat_id: int, ids):
    for mid in ids:
        if not mid:
            continue
        keep(chat_id, mid)
        try:
            await bot.delete_message(chat_id, mid)
        except Exception:  # noqa: BLE001
            pass


async def clear_screen(bot, chat_id: int, except_id: int | None = None):
    """Remove the previous menus and input prompt."""
    ids = [m for m in MENU_MSGS.pop(chat_id, []) if m != except_id]
    p = PROMPT_MSGS.pop(chat_id, None)
    if p and p != except_id:
        ids.append(p)
    await delete_now(bot, chat_id, ids)


async def reply(update: Update, text: str, kb=None, edit: bool = False, kind: str = "menu",
                seconds: int | None = None):
    """Show a message.

    kind="menu"   stays until the next menu replaces it (edited in place for button presses)
    kind="prompt" asks for input; removed as soon as the user answers
    kind="temp"   a notice, deleted after AUTO_DELETE seconds
    """
    chat = update.effective_chat
    bot = update.get_bot()
    if kind == "menu" and edit and update.callback_query and update.callback_query.message:
        m = update.callback_query.message
        edited = True
        try:
            await update.callback_query.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)
        except BadRequest as e:
            # "not modified" is fine; anything else (e.g. a photo result) -> send a new menu instead
            edited = "not modified" in str(e).lower()
        if edited:
            keep(chat.id, m.message_id)          # a notice turned into a menu must not vanish
            await clear_screen(bot, chat.id, except_id=m.message_id)
            MENU_MSGS[chat.id] = [m.message_id]
            return m
    msg = await chat.send_message(text, parse_mode=ParseMode.HTML, reply_markup=kb,
                                  disable_web_page_preview=True)
    if kind == "menu":
        await clear_screen(bot, chat.id)
        MENU_MSGS[chat.id] = [msg.message_id]
    elif kind == "prompt":
        await clear_screen(bot, chat.id)
        PROMPT_MSGS[chat.id] = msg.message_id
    else:
        delete_later(msg, seconds)
    return msg


def is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in ALLOWED)


def allowed(update: Update) -> bool:
    user = update.effective_user
    if not user:
        return False
    if user.id in ALLOWED:
        store.set_current_user(None)
        return True
    if store.is_user_approved(user.id):
        store.set_current_user(user.id)
        return True
    store.set_current_user(None)
    return False


def _uid_of(update: Update) -> int | None:
    return update.effective_user.id if update.effective_user else None


def _fmt_user_line(uid: str, info: dict) -> str:
    name = esc(info.get("name") or "Unknown")
    uname = (info.get("username") or "").lstrip("@").strip()
    u_txt = f"@{esc(uname)}" if uname else "No username"
    return f"<b>{name}</b> ({u_txt}) — <code>{esc(uid)}</code>"


async def show_admin_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, edit: bool = True):
    pending, approved, blocked = store.get_access_lists()
    lines = [
        "👑 <b>Admin Panel — User Access</b>",
        "",
        f"⏳ Pending Requests: <b>{len(pending)}</b>",
        f"✅ Approved Users: <b>{len(approved)}</b>",
        f"🚫 Blocked Users: <b>{len(blocked)}</b>",
    ]
    rows = []

    if pending:
        lines.append("")
        lines.append("<b>⏳ Pending Requests:</b>")
        for idx, (uid, info) in enumerate(list(pending.items())[:15], 1):
            lines.append(f"{idx}. {_fmt_user_line(uid, info)}")
            short = (info.get("name") or uid)[:14]
            rows.append([
                B(f"✅ Approve {short}", callback_data=f"admin:approve:{uid}"),
                B("❌ Decline", callback_data=f"admin:decline:{uid}"),
            ])

    if approved:
        lines.append("")
        lines.append("<b>✅ Approved Users:</b>")
        for idx, (uid, info) in enumerate(list(approved.items())[:15], 1):
            lines.append(f"{idx}. {_fmt_user_line(uid, info)}")
            short = (info.get("name") or uid)[:16]
            rows.append([B(f"🚫 Block {short}", callback_data=f"admin:block:{uid}")])

    if blocked:
        lines.append("")
        lines.append("<b>🚫 Blocked Users:</b>")
        for idx, (uid, info) in enumerate(list(blocked.items())[:15], 1):
            lines.append(f"{idx}. {_fmt_user_line(uid, info)}")
            short = (info.get("name") or uid)[:14]
            rows.append([
                B(f"🔓 Unblock {short}", callback_data=f"admin:unblock:{uid}"),
                B("🗑 Remove", callback_data=f"admin:delblock:{uid}"),
            ])

    if not pending and not approved and not blocked:
        lines.append("")
        lines.append("<i>No user requests yet. When someone starts the bot, their request will appear here.</i>")

    rows.append([B("🔄 Refresh", callback_data="admin:menu"), B("◀️ Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit=edit)


async def deny(update: Update):
    user = update.effective_user
    uid = user.id if user else None
    if update.callback_query:
        await update.callback_query.answer()
    if not ALLOWED:
        text = (f"⚙️ <b>Setup required</b>\nYour Telegram ID: <code>{uid or '?'}</code>\n\n"
                f"Add this line to the <b>.env</b> file in the bot folder:\n"
                f"<code>ALLOWED_USER_IDS={uid or '?'}</code>\nThen restart the bot.")
        if update.effective_chat:
            await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML)
        return

    owner_btn = M([[B(f"💬 Contact {OWNER_NAME}", url=OWNER_URL)]])
    if uid is not None and store.is_user_blocked(uid):
        text = (
            "🚫 <b>Access Restricted</b>\n\n"
            "Your access to this bot has been restricted by the administrator.\n"
            "If you believe this is a mistake, please contact the owner below.\n\n"
            f"👤 <b>Owner:</b> <a href=\"{OWNER_URL}\">{esc(OWNER_NAME)}</a>"
        )
        if update.effective_chat:
            await update.effective_chat.send_message(
                text, parse_mode=ParseMode.HTML, reply_markup=owner_btn, disable_web_page_preview=True
            )
        return

    full_name = (user.full_name if user else "") or "Unknown"
    uname = (user.username if user else "") or ""
    is_new = store.add_pending_user(uid, full_name, uname) if uid is not None else False

    text = (
        "🔒 <b>Access Approval Required</b>\n\n"
        "Welcome! This is a private bot. To use its features, you need permission from the owner.\n\n"
        "Your access request has been submitted for review. You will be notified automatically once approved.\n\n"
        f"👤 <b>Owner:</b> <a href=\"{OWNER_URL}\">{esc(OWNER_NAME)}</a>"
    )
    if update.effective_chat:
        await update.effective_chat.send_message(
            text, parse_mode=ParseMode.HTML, reply_markup=owner_btn, disable_web_page_preview=True
        )

    if is_new and uid is not None:
        u_line = f"@{esc(uname)}" if uname else "No username"
        admin_msg = (
            "🔔 <b>New Access Request</b>\n\n"
            f"👤 <b>Name:</b> {esc(full_name)}\n"
            f"🔗 <b>Username:</b> {u_line}\n"
            f"🆔 <b>User ID:</b> <code>{uid}</code>"
        )
        admin_kb = M([
            [B("✅ Approve", callback_data=f"admin:approve:{uid}"), B("❌ Decline", callback_data=f"admin:decline:{uid}")],
            [B("👑 Open Admin Panel", callback_data="admin:menu")],
        ])
        bot = update.get_bot()
        for aid in ALLOWED:
            try:
                await bot.send_message(aid, admin_msg, parse_mode=ParseMode.HTML, reply_markup=admin_kb)
            except Exception:  # noqa: BLE001
                pass


def device_label() -> str:
    if sys.platform.startswith("win"):
        return "💻 Windows PC"
    mach = (platform.machine() or "").lower()
    if (
        "termux" in os.environ.get("PREFIX", "").lower()
        or os.path.exists("/data/data/com.termux")
        or "arm" in mach
        or "aarch64" in mach
    ):
        return "📱 Phone (Termux)"
    if sys.platform == "darwin":
        return "💻 macOS"
    return "🖥 Linux"


def status_text() -> str:
    s = store.load()
    proxy = store.active_proxy_string()
    return (
        "📊 <b>Status</b>\n"
        f"📲 Device: <b>{device_label()}</b>\n"
        f"🔑 API key: {'✅ Configured' if s['gemini_api_key'] else '❌ Not set'}\n"
        f"🤖 Main model: <code>{esc(s['main_model']) or 'Not set'}</code>\n"
        f"🛟 Backup model: <code>{esc(s['backup_model']) or 'Not set'}</code>\n"
        f"🌐 Proxy: {esc(br.mask_proxy(proxy)) if proxy else 'Off (direct connection)'}\n"
        f"🛡 Verify mode: <b>{'🪪 ID Photo' if s.get('verify_method', 'id_photo') == 'id_photo' else '💳 Virtual Card'}</b>\n"
        f"🪪 ID Photos: {sum(1 for x in store.list_id_photos(s) if store.id_photo_cooldown_remaining(x, s) == 0)}/{len(store.list_id_photos(s))} ready (5d cooldown) | "
        f"💳 Cards: {sum(1 for c in store.list_cards(s) if store.card_cooldown_remaining(c, s) == 0)}/{len(store.list_cards(s))} ready (10d cooldown)\n"
        f"📧 Backup Emails: {'✅ On' if s.get('use_backup_emails', True) else '⏸ Off (manual)'} ({store.email_stats()['unused']} ready / {store.email_stats()['total']} total)\n"
        f"📬 Auto Gmail OTP: {'✅ On (' + esc(s['gmail_address']) + ')' if (s.get('gmail_address') and s.get('gmail_app_password') and s.get('gmail_auto_otp', True)) else ('⏸ Off' if s.get('gmail_address') else '❌ Not set')}\n"
        f"📚 Recipes: {len(store.list_recipes())} saved, {'enabled' if s['use_recipes'] else 'disabled'}\n"
        f"🖥 Browser: {'Headless (hidden)' if HEADLESS else 'Visible window'}\n"
        f"🌐 PC Browser: <b>{br.pc_browser_label(s.get('pc_browser'))}</b> | "
        f"🧩 New Profile: {'✅ On (real profile + warm-up)' if s.get('pc_fresh_chrome_profile') else '⛔ Off (standard)'}\n"
        f"⚡ Auto saved details: {'✅ On (email only → instant start)' if s.get('auto_saved_details') else '⛔ Off (manual)'}\n"
        f"🏷 Version: {VERSION}"
    )


_COUNTRY_NAMES = {
    "US": "United States", "USA": "United States",
    "CA": "Canada", "GB": "United Kingdom", "UK": "United Kingdom",
    "BD": "Bangladesh", "IN": "India", "PK": "Pakistan",
    "DE": "Germany", "FR": "France", "NL": "Netherlands",
    "SG": "Singapore", "AU": "Australia", "JP": "Japan",
    "BR": "Brazil", "MX": "Mexico", "IT": "Italy", "ES": "Spain",
    "SE": "Sweden", "CH": "Switzerland", "IE": "Ireland", "PL": "Poland",
    "TR": "Turkey", "AE": "United Arab Emirates", "SA": "Saudi Arabia",
    "MY": "Malaysia", "ID": "Indonesia", "PH": "Philippines", "VN": "Vietnam",
    "KR": "South Korea", "HK": "Hong Kong", "TW": "Taiwan", "NZ": "New Zealand",
    "RU": "Russia", "UA": "Ukraine", "ZA": "South Africa", "NG": "Nigeria",
}
_NAME_TO_CODE = {v.lower(): k for k, v in _COUNTRY_NAMES.items() if len(k) == 2}
_NAME_TO_CODE["united kingdom"] = "UK"
_NAME_TO_CODE["united states"] = "US"


def _fmt_country_badge(info: dict | None) -> str:
    if not info:
        return "Unknown"
    raw = str(info.get("country") or "").strip()
    if not raw:
        return "Unknown"
    up = raw.upper()
    if up in _COUNTRY_NAMES:
        code = "UK" if up == "GB" else ("US" if up == "USA" else up)
        return f"{code} ({_COUNTRY_NAMES[up]})"
    code = _NAME_TO_CODE.get(raw.lower())
    if code:
        return f"{code} ({raw})"
    return raw


async def _get_live_proxy_badge(app: Application) -> str:
    s = store.load()
    raw = store.active_proxy_string()
    cache_key = raw or "DIRECT"
    cache = app.bot_data.get("ip_badge_cache") or {}
    now = time.time()
    if cache.get("key") == cache_key and (now - float(cache.get("ts") or 0)) < 25.0:
        country_txt = cache.get("country") or "Unknown"
    else:
        country_txt = "Unknown"
        pw = app.bot_data.get("pw")
        if pw:
            try:
                parsed = br.parse_proxy(raw) if raw else None
                info = await br.check_ip(pw, parsed, timeout_ms=3500)
                country_txt = _fmt_country_badge(info)
            except Exception:  # noqa: BLE001
                country_txt = "Offline" if raw else "Unknown"
        app.bot_data["ip_badge_cache"] = {"key": cache_key, "ts": now, "country": country_txt}

    if raw:
        try:
            num = s["proxies"].index(raw) + 1
        except ValueError:
            num = "?"
        return f"Proxy #{num} — {country_txt}"
    return f"Direct — {country_txt}"


def main_text(uid: int | None = None, proxy_badge: str | None = None) -> str:
    if not _uid_is_admin(uid):
        active_rec = store.get_active_recipe()
        rec_line = f"\n📚 <b>Active Recipe:</b> <code>{esc(active_rec['domain'])}</code>" if active_rec else ""
        return (
            "🤖 <b>Automated Sign Up Assistant</b>\n\n"
            "Smart AI-powered bot for fast automated website sign ups, account verification, "
            "and reusable custom site recipes.\n\n"
            f"👤 <b>Created by:</b> <a href=\"{OWNER_URL}\">{esc(OWNER_NAME)}</a>"
            + rec_line
            + "\n\nChoose an option below to get started."
        )
    s = store.load()
    es = store.email_stats()
    em_on = s.get("use_backup_emails", True)
    em_txt = f"{'✅ On' if em_on else '⛔ Off'} ({es['unused']}/{es['total']})"
    if proxy_badge is None:
        raw = store.active_proxy_string()
        if raw:
            num = s["proxies"].index(raw) + 1 if raw in s["proxies"] else "?"
            proxy_badge = f"Proxy #{num}"
        else:
            proxy_badge = "Direct"
    return (
        "🏠 <b>Main Menu</b>\n\n"
        f"📲 Device: <b>{device_label()}</b>\n"
        f"🌐 Proxy: <b>{esc(proxy_badge)}</b>\n"
        f"📧 Backup Emails: <b>{em_txt}</b>\n"
        f"🏷 Version: <b>{VERSION}</b>"
    )


async def render_main_text(app: Application, uid: int | None = None) -> str:
    if not _uid_is_admin(uid):
        return main_text(uid)
    badge = await _get_live_proxy_badge(app)
    return main_text(uid, proxy_badge=badge)


HELP = (
    "❓ <b>Getting Started</b>\n\n"
    "1. <b>🔑 Gemini API Key</b>: add your key (free at aistudio.google.com/apikey).\n"
    "2. <b>🤖 Models</b>: open the model list, tap 📋 to copy a model name, then tap "
    "<b>Set Main Model</b> and paste it. Optionally set a backup model; it is used automatically "
    "when the main model hits its rate limit.\n"
    "3. <b>🚀 New Sign Up</b>: send the link, the email address and the profile details "
    "(name, date of birth, optional password), add optional instructions or a reference screenshot, "
    "then tap Start.\n"
    "4. When a verification code is needed, the bot will ask for it. A screenshot is sent when "
    "the sign up finishes.\n\n"
    "<b>Profile format</b>:\n"
    "<code>First name: John\nLast name: Smith\nDate of birth: 15/08/1998\nPassword: MyPass@2025</code>\n\n"
    "You can also send a link directly to start a sign up.\n\n"
    "Commands: /menu /signup /cancel /models /proxy /status /myid"
)


# ---------------------------------------------------------------- Gemini with fallback

def make_think(progress, use_pb: bool = False):
    async def think(system, parts):
        if use_pb:
            key, main_m, back_m = pb.effective_ai_config()
            models = [m for m in (main_m, back_m) if m]
        else:
            s = store.load()
            key = s["gemini_api_key"]
            models = [m for m in (s["main_model"], s["backup_model"]) if m]
        last = None
        for i, model in enumerate(models):
            for attempt in range(3):
                try:
                    return await gemini.generate_json(key, model, system, parts)
                except gemini.GeminiError as e:
                    last = e
                    log.warning("Gemini %s: %s", model, e)
                    if e.status in (500, 502, 503, 504) and attempt < 2:
                        await asyncio.sleep(4)
                        continue
                    if e.rate_limited and i == len(models) - 1 and attempt < 2:
                        await progress("⏳ Gemini rate limit reached. Retrying in 30 seconds")
                        await asyncio.sleep(30)
                        continue
                    break
                except httpx.HTTPError as e:
                    last = e
                    await asyncio.sleep(4)
            if i < len(models) - 1:
                await progress(f"🛟 Main model unavailable. Switching to backup ({models[i + 1]})")
        raise RuntimeError(f"Gemini is unavailable: {last}")
    return think


# ---------------------------------------------------------------- commands

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    context.user_data["await"] = None
    await reply(update, await render_main_text(context.application, _uid_of(update)), kb_main(_uid_of(update)))


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_chat.send_message(
        f"Your Telegram ID: <code>{update.effective_user.id}</code>", parse_mode=ParseMode.HTML)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    if not is_admin(update):
        await reply(update, "⛔ Admin access only.", kind="temp")
        return
    await reply(update, status_text(), kb_back())


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    context.user_data["await"] = None
    context.user_data.pop("su", None)
    job = context.application.bot_data.get("job")
    if job and not job["task"].done():
        job["task"].cancel()
        await reply(update, "⛔ Cancelling the running sign up…", kind="temp")
    else:
        await reply(update, "Cancelled.", kb_main(_uid_of(update)))


async def cmd_signup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    await start_signup_flow(update, context)


async def cmd_models(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    if not is_admin(update):
        await reply(update, "⛔ Admin access only.", kind="temp")
        return
    await show_model_list(update, context)


async def cmd_proxy_number(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/useproxy N, /testproxy N, /delproxy N"""
    if not allowed(update):
        return await deny(update)
    cmd = update.message.text.split()[0].lstrip("/").split("@")[0].lower()
    proxies = store.get("proxies")
    try:
        i = int(context.args[0]) - 1
        raw = proxies[i]
        if i < 0:
            raise IndexError
    except (IndexError, ValueError):
        await reply(update, f"Usage: <code>/{cmd} 3</code> (a number from 1 to {len(proxies)})", kind="temp",
                    seconds=INFO_DELETE)
        return
    if cmd == "useproxy":
        store.clear_proxy_cooldown(raw)
        store.set("active_proxy", i)
        await reply(update, f"✅ Proxy {i + 1} is now active.", kind="temp")
    elif cmd == "testproxy":
        await proxy_test(update, context, i)
    else:
        store.remove_proxies([raw])
        await reply(update, f"🗑 Proxy {i + 1} deleted.", kind="temp")


async def cmd_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    await send_accounts_file(update, context)


async def cmd_proxy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    if not is_admin(update):
        await reply(update, "⛔ Admin access only.", kind="temp")
        return
    await show_proxy_menu(update, context)


# ---------------------------------------------------------------- API key

async def show_key_menu(update, context, edit=True):
    key = store.get("gemini_api_key")
    shown = f"<code>{esc(key[:6])}…{esc(key[-4:])}</code>" if key else "❌ Not set"
    text = ("🔑 <b>Gemini API Key</b>\n\n"
            f"Current key: {shown}\n\n"
            "Get a key at aistudio.google.com/apikey")
    kb = M([[B("✏️ Set / Change Key", callback_data="key:set")],
            [B("🗑 Remove Key", callback_data="key:del")],
            [B("◀️ Main Menu", callback_data="menu")]])
    await reply(update, text, kb, edit)


async def handle_key_text(update, context, text):
    try:
        await update.message.delete()   # don't leave the key sitting in the chat
    except BadRequest:
        pass
    msg = await reply(update, "⏳ Verifying key…", kind="prompt")
    try:
        models = await gemini.list_models(text.strip())
    except (gemini.GeminiError, httpx.HTTPError) as e:
        await msg.edit_text(f"❌ Invalid key: {esc(e)}\n\nSend another key or /cancel", parse_mode=ParseMode.HTML)
        return
    PROMPT_MSGS.pop(msg.chat_id, None)
    delete_later(msg, INFO_DELETE)
    store.set("gemini_api_key", text.strip())
    context.application.bot_data["models_cache"] = models
    context.user_data["await"] = None
    usable = sum(1 for m in models if gemini.describe_model(m)[0])
    await msg.edit_text(
        "✅ Key saved. Your message was deleted for security.\n"
        f"{len(models)} models available, {usable} suitable for sign ups.",
        reply_markup=M([[B("📋 View Model List", callback_data="model:list")],
                        [B("◀️ Main Menu", callback_data="menu")]]))


# ---------------------------------------------------------------- models

async def show_model_menu(update, context, edit=True):
    s = store.load()
    text = ("🤖 <b>Models</b>\n\n"
            f"Main model: <code>{esc(s['main_model']) or 'Not set'}</code>\n"
            f"Backup model: <code>{esc(s['backup_model']) or 'Not set'}</code>\n"
            "<i>The backup is used automatically when the main model hits a limit.</i>\n\n"
            "<b>Which model to use</b>\n"
            "• <b>flash</b>: recommended main model, fast and accurate\n"
            "• <b>flash-lite</b>: fastest, highest free limits; simple sites or backup\n"
            "• <b>pro</b>: most capable but slower, lower free limits; complex sites\n"
            "• <b>preview</b> models may be discontinued at any time")
    kb = M([[B("📋 Model List", callback_data="model:list")],
            [B("⭐ Set Main Model", callback_data="model:set_main"),
             B("🛟 Set Backup", callback_data="model:set_backup")],
            [B("🧪 Test Models", callback_data="model:test"),
             B("🚫 Remove Backup", callback_data="model:clear_backup")],
            [B("◀️ Main Menu", callback_data="menu")]])
    await reply(update, text, kb, edit)


async def fetch_models(context, force=False):
    key = store.get("gemini_api_key")
    if not key:
        raise gemini.GeminiError("Please set a Gemini API key first")
    cache = context.application.bot_data.get("models_cache")
    if cache and not force:
        return cache
    models = await gemini.list_models(key)
    context.application.bot_data["models_cache"] = models
    return models


async def show_model_list(update, context):
    chat = update.effective_chat
    try:
        models = await fetch_models(context, force=True)
    except (gemini.GeminiError, httpx.HTTPError) as e:
        await reply(update, f"❌ {esc(e)}", M([[B("🔑 API Key", callback_data="key:menu")]]), kind="temp",
                    seconds=INFO_DELETE)
        return
    await clear_screen(update.get_bot(), chat.id)
    sent = []
    good, bad = [], []
    for m in models:
        ok, note = gemini.describe_model(m)
        (good if ok else bad).append((gemini.short_name(m["name"]), note))
    good.sort(key=lambda x: x[0], reverse=True)

    lines = ["📋 <b>Available Models</b>",
             "Tap a name, or a 📋 button below, to copy it.", "",
             f"✅ <b>Suitable for sign ups ({len(good)})</b>"]
    lines += [f"<code>{esc(n)}</code>\n   {esc(note)}" for n, note in good]
    lines += ["", f"⛔ <b>Not suitable ({len(bad)})</b>"]
    lines += [f"<code>{esc(n)}</code>" for n, _ in sorted(bad)]

    chunk = ""
    for line in lines:
        if len(chunk) + len(line) > 3800:
            sent.append(await chat.send_message(chunk, parse_mode=ParseMode.HTML))
            chunk = ""
        chunk += line + "\n"
    rows = [[B(f"📋 {n}", copy_text=CopyTextButton(text=n))] for n, _ in good[:40]]
    rows.append([B("⭐ Set Main Model", callback_data="model:set_main"),
                 B("🛟 Set Backup", callback_data="model:set_backup")])
    rows.append([B("◀️ Main Menu", callback_data="menu")])
    sent.append(await chat.send_message(chunk, parse_mode=ParseMode.HTML, reply_markup=M(rows)))
    MENU_MSGS[chat.id] = [m.message_id for m in sent]


async def handle_model_text(update, context, text, slot):
    name = gemini.short_name(text.strip().strip("`").strip())
    msg = await reply(update, f"⏳ Testing <code>{esc(name)}</code>…", kind="prompt")
    try:
        models = await fetch_models(context)
        names = {gemini.short_name(m["name"]) for m in models}
        if name not in names:
            await msg.edit_text("❌ No model with this name is available for your key. "
                                "Copy a name from the list and send it again, or /cancel",
                                reply_markup=M([[B("📋 Model List", callback_data="model:list")]]))
            return
        await gemini.quick_test(store.get("gemini_api_key"), name)
    except (gemini.GeminiError, httpx.HTTPError) as e:
        await msg.edit_text(f"❌ This model is not working: {esc(e)}\nSend another model name, or /cancel",
                            parse_mode=ParseMode.HTML)
        return
    store.set("main_model" if slot == "main" else "backup_model", name)
    context.user_data["await"] = None
    PROMPT_MSGS.pop(msg.chat_id, None)
    delete_later(msg, INFO_DELETE)
    label = "Main model" if slot == "main" else "Backup model"
    await msg.edit_text(f"✅ {label} set to <code>{esc(name)}</code>", parse_mode=ParseMode.HTML,
                        reply_markup=M([[B("🤖 Models", callback_data="model:menu")],
                                        [B("◀️ Main Menu", callback_data="menu")]]))


async def test_models(update, context):
    s = store.load()
    lines = ["🧪 <b>Model Test</b>"]
    for label, name in (("Main", s["main_model"]), ("Backup", s["backup_model"])):
        if not name:
            lines.append(f"{label}: not set")
            continue
        try:
            await gemini.quick_test(s["gemini_api_key"], name)
            lines.append(f"{label}: <code>{esc(name)}</code> ✅ Working")
        except (gemini.GeminiError, httpx.HTTPError) as e:
            lines.append(f"{label}: <code>{esc(name)}</code> ❌ {esc(str(e)[:150])}")
    await reply(update, "\n".join(lines), M([[B("🤖 Models", callback_data="model:menu")]]),
                kind="temp", seconds=INFO_DELETE)


# ---------------------------------------------------------------- proxies

PROXIES_PER_PAGE = 10


def fmt_cooldown(seconds: int) -> str:
    """Human-readable remaining cooldown, e.g. '9d 23h', '5h 42m', or '12m'."""
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    mins = (rem + 59) // 60
    if mins == 60:
        hours += 1
        mins = 0
    if hours >= 24:
        days, rem_h = divmod(hours, 24)
        return f"{days}d {rem_h}h" if rem_h else f"{days}d"
    if hours and mins:
        return f"{hours}h {mins}m"
    if hours:
        return f"{hours}h"
    return f"{max(1, mins)}m" if seconds else "0m"


def has_valid_location(info) -> bool:
    """True only when lookup returned both an IP and a country/location."""
    return isinstance(info, dict) and bool(str(info.get("ip") or "").strip()) and bool(str(info.get("country") or "").strip())


def is_us_info(info) -> bool:
    """Return True only when the IP lookup confirms United States with a valid IP."""
    if not has_valid_location(info):
        return False
    country = str(info.get("country") or "").strip().lower()
    return country in ("us", "usa", "united states", "united states of america")


async def check_proxy_reliable(pw, raw: str, retries: int = 3, delay: float = 4.0) -> tuple[str, dict | None]:
    """Verify a proxy with multiple retries so temporary hiccups never falsely mark it dead.

    Returns:
      ("us", info)     - working US proxy with valid IP & location
      ("non_us", info) - working proxy confirmed outside the US
      ("dead", None)   - failed connection or missing IP/location on all retries
    """
    parsed = br.parse_proxy(raw)
    for attempt in range(retries):
        try:
            info = await br.check_ip(pw, parsed)
            if has_valid_location(info):
                if is_us_info(info):
                    return "us", info
                return "non_us", info
        except Exception:  # noqa: BLE001
            pass
        if attempt + 1 < retries:
            await asyncio.sleep(delay)
    return "dead", None


async def check_many_reliable(pw, raws: list[str], retries: int = 3, delay: float = 4.0,
                              concurrency: int = 6) -> dict[str, tuple[str, dict | None]]:
    """Test many proxies concurrently, retrying any failure before declaring it dead."""
    sem = asyncio.Semaphore(concurrency)
    out: dict[str, tuple[str, dict | None]] = {}

    async def one(raw: str):
        async with sem:
            try:
                out[raw] = await check_proxy_reliable(pw, raw, retries=retries, delay=delay)
            except Exception:  # noqa: BLE001
                out[raw] = ("dead", None)

    await asyncio.gather(*(one(r) for r in raws))
    return out


async def show_proxy_menu(update, context, edit=False, page: int | None = None):
    s = store.load()
    proxies, active = s["proxies"], s["active_proxy"]
    now = time.time()
    total = len(proxies)
    total_pages = max(1, (total + PROXIES_PER_PAGE - 1) // PROXIES_PER_PAGE)
    if page is None:
        default_page = (active // PROXIES_PER_PAGE) if (active is not None and 0 <= active < total) else 0
        page = context.user_data.get("proxy_page", default_page)
    page = max(0, min(int(page), total_pages - 1))
    context.user_data["proxy_page"] = page

    ready_count = sum(1 for p in proxies if store.proxy_cooldown_remaining(p, s, now) == 0)
    cd_count = total - ready_count
    lines = [f"🌐 <b>Proxy / IP</b> (v{VERSION})", ""]
    lines.append("Current connection: " + (f"Proxy {active + 1}" if active is not None and active < total
                                            else "🏠 Direct (no proxy)"))
    lines.append(f"Saved proxies: {total} US ({ready_count} ready, {cd_count} on 6h cooldown)")
    lines.append(f"Auto switch: {'✅ On (always uses a working US proxy)' if s.get('auto_switch') else '⛔ Off'}")
    if s.get("last_proxy_check"):
        lines.append(f"Last health check: {esc(s['last_proxy_check'])}")
    lines.append("")
    if proxies:
        lines.append("✅ = active, 🔴 = ready, ⏳ = 6h cooldown. Dead IPs are re-checked multiple times before removal.")
    else:
        lines.append("No proxies saved.")
    rows = []
    start = page * PROXIES_PER_PAGE
    end = min(start + PROXIES_PER_PAGE, total)
    for i in range(start, end):
        rem = store.proxy_cooldown_remaining(proxies[i], s, now)
        if rem > 0:
            btn_label = f"⏳ Use {i + 1} ({fmt_cooldown(rem)})"
        elif i == active:
            btn_label = f"✅ Use {i + 1}"
        else:
            btn_label = f"🔴 Use {i + 1}"
        rows.append([B(btn_label, callback_data=f"proxy:use:{i}"),
                     B(f"🧪 Test {i + 1}", callback_data=f"proxy:test:{i}"),
                     B(f"🗑 {i + 1}", callback_data=f"proxy:del:{i}")])
    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(B("◀️ Prev", callback_data=f"proxy:page:{page - 1}"))
        nav.append(B(f"📄 {page + 1}/{total_pages}", callback_data="proxy:noop"))
        if page < total_pages - 1:
            nav.append(B("Next ▶️", callback_data=f"proxy:page:{page + 1}"))
        rows.append(nav)
    rows.append([B("➕ Add Proxies", callback_data="proxy:add"),
                 B("🧪 Test All", callback_data="proxy:testall")])
    rows.append([B("🔁 Auto Switch: " + ("On" if s.get("auto_switch") else "Off"), callback_data="proxy:auto"),
                 B("🔒 Block Direct IP: " + ("On" if s.get("require_proxy", False) else "Off"), callback_data="proxy:req")])
    rows.append([B("🏠 Disable Proxy", callback_data="proxy:off"),
                 B("🔎 Check Current IP", callback_data="proxy:ip")])
    rows.append([B("◀️ Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit)


async def notify_removed(bot, chat_ids, removed: list[str], reason: str):
    """Tell the user which confirmed dead or non-US proxies were deleted automatically."""
    if not removed:
        return
    lines = [f"🗑 <b>Removed {len(removed)} proxy(s)</b> ({reason})", ""]
    lines += [f"❌ <code>{esc(br.mask_proxy(p))}</code>" for p in removed[:40]]
    if len(removed) > 40:
        lines.append(f"… and {len(removed) - 40} more")
    left = len(store.get("proxies"))
    lines += ["", f"{left} US proxy(s) remaining." if left else "⚠️ No proxies remaining."]
    for cid in chat_ids:
        try:
            delete_later(await bot.send_message(cid, "\n".join(lines), parse_mode=ParseMode.HTML),
                         INFO_DELETE * 2)
        except Exception:  # noqa: BLE001
            pass


async def check_and_clean(pw, use_strikes: bool = True, retries: int = 3, delay: float = 4.0) -> tuple[int, list[str], int]:
    """Test every proxy with retries. Returns (working_us, removed, warning_count).

    Confirmed non-US proxies are removed immediately.
    Proxies that fail all retries get a strike and are only deleted as dead after DEAD_STRIKES
    consecutive failed check rounds (or immediately if use_strikes=False).
    """
    proxies = store.get("proxies")
    if not proxies:
        return 0, [], 0
    results = await check_many_reliable(pw, proxies, retries=retries, delay=delay)
    removed, warnings, working = [], 0, 0
    for p in proxies:
        status, _info = results.get(p, ("dead", None))
        if status == "us":
            working += 1
            store.reset_proxy_fail(p)
        elif status == "non_us":
            removed.append(p)
        else:
            if use_strikes:
                strikes = store.record_proxy_fail(p)
                if strikes >= DEAD_STRIKES:
                    removed.append(p)
                else:
                    warnings += 1
            else:
                removed.append(p)
    if removed:
        store.remove_proxies(removed)
    store.set("last_proxy_check", time.strftime("%Y-%m-%d %H:%M"))
    return working, removed, warnings


async def test_all_proxies(update, context):
    proxies = store.get("proxies")
    if not proxies:
        await reply(update, "No proxies saved.", kind="temp")
        return
    msg = await reply(update, f"⏳ Testing {len(proxies)} proxies (3 retries each, US only)…", kind="temp", seconds=0)
    working, removed, warnings = await check_and_clean(
        context.application.bot_data["pw"], use_strikes=True, retries=3, delay=3.0
    )
    summary = f"🧪 Test complete: ✅ {working} US working, 🗑 {len(removed)} dead/non-US removed."
    if warnings:
        summary += f"\n⚠️ {warnings} proxy(s) temporarily unreachable — kept for re-check on next cycle."
    await msg.edit_text(summary, reply_markup=M([[B("🌐 Proxy Menu", callback_data="proxy:menu")]]))
    delete_later(msg, INFO_DELETE)
    await notify_removed(update.get_bot(), [update.effective_chat.id], removed, "confirmed dead or non-US")


async def proxy_maintenance(app: Application):
    """Every hour: multi-retry check of all proxies; only delete dead ones after consecutive failed rounds."""
    await asyncio.sleep(60)
    while True:
        try:
            job = app.bot_data.get("job")
            if store.get("proxies") and not (job and not job["task"].done()):
                working, removed, warnings = await check_and_clean(
                    app.bot_data["pw"], use_strikes=True, retries=3, delay=5.0
                )
                log.info("Hourly proxy check: %s US working, %s removed, %s pending re-check",
                         working, len(removed), warnings)
                await notify_removed(app.bot, ALLOWED, removed, "hourly check: confirmed dead or non-US")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("proxy maintenance failed")
        await asyncio.sleep(PROXY_CHECK_EVERY)


async def pick_working_proxy(pw, progress):
    """Decide the connection for a sign up. Returns (raw, parsed, ip_info, removed).

    - Proxies on 6-hour cooldown are skipped until ready.
    - Confirmed non-US proxies are removed immediately.
    - Connection/location failures are retried before skipping, and only deleted after DEAD_STRIKES.
    """
    s = store.load()
    proxies = list(s["proxies"])
    active = store.active_proxy_string()
    auto = s.get("auto_switch")
    if not proxies or (not active and not auto):
        if s.get("require_proxy", False):
            raise RuntimeError(
                "No proxy is active (Block Direct IP is On). Select a proxy or turn on Auto Switch in 🌐 Proxy / IP — "
                "blocked direct Wi-Fi/mobile connection to protect your IP."
            )
        return None, None, None, []

    now = time.time()
    start = proxies.index(active) if active in proxies else 0
    order = proxies[start:] + proxies[:start]
    ready = [p for p in order if store.proxy_cooldown_remaining(p, s, now) == 0]

    if not ready:
        soonest = store.soonest_available_proxy(s)
        if soonest:
            idx, rem = soonest
            raise RuntimeError(
                f"All saved proxies are on 6-hour cooldown. Proxy {idx + 1} will be ready in "
                f"{fmt_cooldown(rem)}. The sign up was not started on your direct connection."
            )
        raise RuntimeError("No proxies available. The sign up was not started on your direct connection.")

    if not auto:
        cand = ready[0]
        if cand != active:
            await progress(
                f"⏳ Proxy {proxies.index(active) + 1} is on cooldown — switching to proxy {proxies.index(cand) + 1}"
            )
        status, info = await check_proxy_reliable(pw, cand, retries=3, delay=3.0)
        if status == "us":
            store.reset_proxy_fail(cand)
            store.set("active_proxy", store.get("proxies").index(cand))
            return cand, br.parse_proxy(cand), info, []
        if status == "non_us":
            store.remove_proxies([cand])
            raise RuntimeError(
                f"The selected proxy is not in the United States ({(info or {}).get('country') or 'unknown'}) "
                "and was removed. The sign up was not started on your direct connection."
            )
        strikes = store.record_proxy_fail(cand)
        if strikes >= DEAD_STRIKES:
            store.remove_proxies([cand])
        raise RuntimeError("The selected proxy has no connection or IP location after retries, so the sign up "
                           "was not started on your direct connection. Turn on Auto Switch or choose another proxy.")

    removed = []
    for i, cand in enumerate(ready):
        if i or cand != active:
            await progress(f"🔁 Trying proxy {proxies.index(cand) + 1} of {len(proxies)}")
        status, info = await check_proxy_reliable(pw, cand, retries=2, delay=2.5)
        if status == "us":
            store.reset_proxy_fail(cand)
            if removed:
                store.remove_proxies(removed)
            store.set("active_proxy", store.get("proxies").index(cand))
            return cand, br.parse_proxy(cand), info, removed
        if status == "non_us":
            removed.append(cand)
            continue
        strikes = store.record_proxy_fail(cand)
        if strikes >= DEAD_STRIKES:
            removed.append(cand)
    if removed:
        store.remove_proxies(removed)
    s_after = store.load()
    soonest = store.soonest_available_proxy(s_after)
    if soonest and soonest[1] > 0:
        idx, rem = soonest
        raise RuntimeError(
            f"No working ready US proxy found right now. Remaining proxies are on 6-hour cooldown — "
            f"Proxy {idx + 1} will be ready in {fmt_cooldown(rem)}. "
            "The sign up was not started on your direct connection."
        )
    raise RuntimeError("None of the ready proxies responded with a working US IP/location right now. "
                       "The sign up was not started on your direct connection.")


async def ip_report(context, raw: str | None) -> str:
    proxy = br.parse_proxy(raw) if raw else None
    info = await br.check_ip(context.application.bot_data["pw"], proxy, HEADLESS)
    where = ", ".join(x for x in (info.get("city"), info.get("region"), info.get("country")) if x)
    org = info.get("org", "")
    return (f"IP: <code>{esc(info.get('ip'))}</code>"
            + (f"\nLocation: {esc(where)}" if where else "")
            + (f"\nProvider: {esc(org)}" if org else ""))


async def proxy_test(update, context, idx):
    proxies = store.get("proxies")
    raw = proxies[idx] if idx is not None and idx < len(proxies) else None
    label = f"Proxy {idx + 1}" if raw else "Direct connection"
    msg = await reply(update, f"⏳ Testing {label}…", kind="temp", seconds=0)
    try:
        text = f"✅ {label} is working.\nWebsites will see:\n" + await ip_report(context, raw)
        if raw:
            store.mark_alive(raw)
            store.reset_proxy_fail(raw)
    except Exception as e:  # noqa: BLE001
        text = f"❌ {label} is not working: {esc(str(e)[:200])}"
        if raw:
            store.mark_dead([raw])
    await msg.edit_text(text, parse_mode=ParseMode.HTML,
                        reply_markup=M([[B("🌐 Proxy Menu", callback_data="proxy:menu")]]))
    delete_later(msg, INFO_DELETE)


async def handle_proxy_text(update, context, text):
    candidates, errors = [], []
    s = store.load()
    existing = set(s["proxies"])
    for line in [x.strip() for x in text.splitlines() if x.strip()]:
        try:
            br.parse_proxy(line)
            if line not in existing and line not in candidates:
                candidates.append(line)
        except ValueError as e:
            errors.append(f"<code>{esc(line[:60])}</code>: {esc(e)}")
    try:
        await update.message.delete()   # contains proxy password
    except BadRequest:
        pass
    context.user_data["await"] = None

    if not candidates:
        out = ["❌ Could not parse:\n" + "\n".join(errors)] if errors else ["Nothing new was added."]
        await reply(update, "\n".join(out),
                    M([[B("🌐 Proxy Menu", callback_data="proxy:menu")]]), kind="temp", seconds=INFO_DELETE)
        return

    msg = await reply(
        update,
        f"⏳ Testing {len(candidates)} proxy(s) with retries (keeping working United States proxies only)…",
        kind="temp", seconds=0,
    )
    results = await check_many_reliable(context.application.bot_data["pw"], candidates, retries=3, delay=3.0)
    kept, dead, non_us = [], [], []
    for p in candidates:
        status, _info = results.get(p, ("dead", None))
        if status == "us":
            kept.append(p)
        elif status == "non_us":
            non_us.append(p)
        else:
            dead.append(p)

    s = store.load()
    for p in kept:
        if p not in s["proxies"]:
            s["proxies"].append(p)
    if s["proxies"] and (s.get("active_proxy") is None or s["active_proxy"] >= len(s["proxies"])):
        s["active_proxy"] = 0
    s["last_proxy_check"] = time.strftime("%Y-%m-%d %H:%M")
    store.save(s)

    out = [
        f"✅ <b>{len(kept)} working US proxy(s) saved.</b> Your message was deleted for security.",
        f"🗑 Auto-removed: {len(dead)} dead, {len(non_us)} non-US.",
        f"🌐 Total US proxies ready: {len(s['proxies'])}",
    ]
    if errors:
        out.append("❌ Could not parse:\n" + "\n".join(errors))
    await msg.edit_text("\n".join(out), parse_mode=ParseMode.HTML,
                        reply_markup=M([[B("🌐 Proxy Menu", callback_data="proxy:menu")]]))
    delete_later(msg, INFO_DELETE)


# ---------------------------------------------------------------- recipes

async def show_recipe_menu(update, context, edit=True):
    recs = store.list_recipes()
    on = store.get("use_recipes")
    active_dom = (store.get("active_recipe") or "").strip().lower()
    lines = [
        "📚 <b>Recipes</b>",
        "Add custom step-by-step instructions &amp; marked screenshots for any site, or use auto-saved flows. "
        "Select a recipe as <b>Active</b> so 🚀 New Sign Up starts on that site automatically.",
        "",
        f"Status: {'✅ Enabled' if on else '⛔ Disabled'}",
        f"⭐ Active Recipe: <code>{esc(active_dom)}</code>" if active_dom else "⭐ Active Recipe: <i>None (asks site link)</i>",
        "",
    ]
    rows = []
    if recs:
        for i, (domain, n) in enumerate(recs):
            is_act = domain.lower() == active_dom
            star = "⭐ " if is_act else ""
            lines.append(f"{i + 1}. {star}<b>{esc(domain)}</b> ({esc(n)})")
            rows.append([
                B(f"{'✅ ' if is_act else '⭐ '}{i + 1}. {domain[:18]}", callback_data=f"rec:view:{i}"),
                B("👁️", callback_data=f"rec:export:{i}"),
                B("🗑", callback_data=f"rec:del:{i}"),
            ])
    else:
        lines.append("<i>No recipes saved yet. Tap ➕ Add Recipe to create one with AI.</i>")
    rows.append([B("➕ Add Recipe", callback_data="rec:add")])
    if active_dom:
        rows.append([B("🚫 No Recipe (Clear Active)", callback_data="rec:clear_active")])
    rows.append([B("⛔ Disable Recipes" if on else "✅ Enable Recipes", callback_data="rec:toggle")])
    rows.append([B("◀️ Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit)


async def show_recipe_detail(update, context, idx: int, edit=True):
    recs = store.list_recipes()
    if idx < 0 or idx >= len(recs):
        return await show_recipe_menu(update, context, edit=edit)
    dom, summary = recs[idx]
    rec = store.load_recipe(dom) or {}
    active_dom = (store.get("active_recipe") or "").strip().lower()
    is_act = dom.lower() == active_dom
    lines = [
        f"📚 <b>Recipe: {esc(dom)}</b>" + (" ⭐ <i>(Active)</i>" if is_act else ""),
        f"🔗 Site: {esc(rec.get('start_url') or dom)}",
        f"📊 Saved: {esc(summary)}",
    ]
    if (rec.get("instructions") or "").strip():
        lines.append("")
        lines.append("<b>📝 Instructions:</b>")
        lines.append(esc(rec["instructions"][:900]))
    if (rec.get("ai_plan") or "").strip():
        lines.append("")
        lines.append("<b>🤖 AI Plan:</b>")
        lines.append(esc(rec["ai_plan"][:900]))
    n_imgs = len(rec.get("guide_images") or [])
    if n_imgs:
        lines.append(f"\n📸 Marked screenshots attached: <b>{n_imgs}</b>")
    rows = [
        [B("🚫 Unselect Active" if is_act else "⭐ Set as Active Recipe", callback_data=f"rec:activate:{idx}")],
        [B("👁️ View / Copy Full Recipe", callback_data=f"rec:export:{idx}")],
        [B("🗑 Delete Recipe", callback_data=f"rec:del:{idx}")],
        [B("◀️ Back to Recipes", callback_data="rec:menu")],
    ]
    await reply(update, "\n".join(lines), M(rows), edit=edit)


async def analyze_recipe_with_ai(update, context):
    ud = context.user_data
    draft = ud.get("rec_draft")
    if not draft or not draft.get("url"):
        await reply(update, "Recipe draft expired. Please start again from 📚 Recipes.", kb_main(_uid_of(update)))
        return
    s = store.load()
    api_key = s.get("gemini_api_key") or ""
    model = s.get("main_model") or ""
    url = draft["url"]
    inst = draft.get("instructions", "")
    photos: list[bytes] = draft.get("photos") or []

    if not api_key or not model:
        # Save directly if API key/model is not configured
        dom = domain_of(url)
        store.save_custom_recipe(dom, url, inst, guide_images_bytes=photos)
        store.set("active_recipe", dom)
        store.set("last_url", url)
        ud.pop("rec_draft", None)
        ud["await"] = None
        await reply(update, f"✅ Recipe saved &amp; set active for <code>{esc(dom)}</code>.", kind="temp")
        await show_recipe_menu(update, context, edit=False)
        return

    await reply(update, "🤖 Analyzing your recipe instructions &amp; screenshots with Gemini…", kind="temp")
    sys_prompt = (
        "You are an expert browser-automation recipe planner. The user is teaching a signup bot "
        "how to sign up on a website. Their instructions may be written in Bengali, Banglish, or casual English, "
        "and may include marked screenshots (colored circles/arrows showing where to click or type). "
        "Understand their natural-language instructions completely and convert them into a clear, actionable, "
        "numbered English step-by-step signup recipe that the browser agent can follow directly. "
        "Return ONLY valid JSON with three keys: "
        '{"summary": "clear numbered English step-by-step recipe (Step 1: ..., Step 2: ..., up to 12 steps)", '
        '"required_fields": ["list of needed user inputs from: name, dob, gender, password, username, phone, referral_code, id_photo, card"], '
        '"questions": ["at most 2 short clarifying questions ONLY if a critical step is genuinely unclear, otherwise []"]}.'
    )
    parts = [
        gemini.text_part(
            f"Website URL: {url}\n\nUser instructions:\n{inst or '(none provided yet)'}"
        )
    ]
    for i, pb in enumerate(photos[:4], 1):
        parts.append(gemini.text_part(f"Marked reference screenshot #{i}:"))
        parts.append(gemini.image_part(pb))

    ai_summary = ""
    questions: list[str] = []
    ai_fields: list[str] = []
    try:
        res = await gemini.generate_json(api_key, model, sys_prompt, parts)
        ai_summary = str(res.get("summary") or "").strip()
        raw_q = res.get("questions") or []
        if isinstance(raw_q, list):
            questions = [str(q).strip() for q in raw_q if str(q).strip()][:2]
        raw_f = res.get("required_fields") or []
        if isinstance(raw_f, list):
            ai_fields = [str(x).strip().lower() for x in raw_f if str(x).strip()]
    except Exception:  # noqa: BLE001
        ai_summary = ""
        questions = []

    inferred = store.infer_recipe_fields(inst, ai_summary)
    req_fields = list(dict.fromkeys(ai_fields + [x for x in inferred if x not in ai_fields]))
    draft["ai_plan"] = ai_summary
    draft["required_fields"] = req_fields
    dom = domain_of(url)
    lines = [f"🤖 <b>Recipe Review — {esc(dom)}</b>"]
    if ai_summary:
        lines.append("")
        lines.append("<b>Understood Steps:</b>")
        lines.append(esc(ai_summary[:1200]))
    if req_fields:
        lines.append(f"\n📋 <b>Required Info:</b> {esc(', '.join(req_fields))}")
    if photos:
        lines.append(f"\n📸 Marked screenshots ready: <b>{len(photos)}</b>")
    if questions:
        lines.append("")
        lines.append("<b>❓ Gemini has a quick question before saving:</b>")
        for idx, q in enumerate(questions, 1):
            lines.append(f"{idx}. {esc(q)}")
        lines.append("")
        lines.append("<i>Reply with your clarification, or tap Save Now to save as-is.</i>")
        ud["await"] = "rec_clarify"
    else:
        lines.append("")
        lines.append("✅ Everything looks clear! Tap below to save and set this recipe as Active.")
        ud["await"] = "rec_clarify"
    await reply(
        update,
        "\n".join(lines),
        M([
            [B("✅ Save & Set Active", callback_data="rec:save_now")],
            [B("❌ Cancel", callback_data="rec:cancel")],
        ]),
        kind="prompt",
    )


# ---------------------------------------------------------------- saved accounts

async def show_accounts_menu(update, context, edit=True):
    items = store.list_accounts()
    lines = ["📁 <b>Saved Accounts</b>",
             "Every successful sign up is saved here automatically.", "",
             f"Total: <b>{len(items)}</b>"]
    for a in items[-5:][::-1]:
        lines.append(f"• {esc(a.get('site'))}: {esc(a.get('email'))} ({esc(a.get('created_at'))})")
    rows = []
    if items:
        rows.append([
            B("📄 Download File", callback_data="acc:file"),
            B("🗑 Delete All", callback_data="acc:del_ask"),
        ])
    rows.append([B("◀️ Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit)


def accounts_text(items: list[dict]) -> str:
    out = [f"Saved accounts ({len(items)})", f"Exported {time.strftime('%Y-%m-%d %H:%M')}", "=" * 40, ""]
    for i, a in enumerate(items, 1):
        name = a.get("name") or " ".join(x for x in (a.get("first_name"), a.get("last_name")) if x)
        out += [f"{i}. {a.get('site', '')}",
                f"   Email:         {a.get('email', '')}",
                f"   Name:          {name or '-'}",
                f"   Date of birth: {a.get('dob') or '-'}",
                f"   Created:       {a.get('created_at', '')}",
                ""]
    return "\r\n".join(out)


async def send_accounts_file(update, context):
    items = store.list_accounts()
    if not items:
        await reply(update, "No accounts saved yet.", kind="temp")
        return
    data = accounts_text(items).encode("utf-8-sig")
    await update.effective_chat.send_document(
        document=data, filename=f"accounts_{time.strftime('%Y%m%d_%H%M')}.txt",
        caption=f"📁 {len(items)} saved account(s)")


# ---------------------------------------------------------------- site guides

GUIDE_EXAMPLE = (
    "<code>example.com\n"
    "1. Enter the email and click Continue.\n"
    "2. Enter the verification code and click Continue.\n"
    "3. Enter first name, last name and date of birth, then click Continue.</code>"
)


async def show_guide_menu(update, context, edit=True):
    user = {k.lower(): v for k, v in (store.get("site_guides") or {}).items()}
    builtin = [d for d in store.all_guides() if d not in user]
    lines = ["📝 <b>Site Guides</b>",
             "A guide tells the AI the exact sign up steps for a site, so it does not waste steps "
             "exploring. It is used together with recipes.", ""]
    rows = []
    for i, d in enumerate(sorted(user)):
        lines.append(f"{i + 1}. {esc(d)}")
        rows.append([B(f"👁 {d[:28]}", callback_data=f"guide:view:{i}"),
                     B("🗑", callback_data=f"guide:del:{i}")])
    if builtin:
        lines.append("Built-in: " + esc(", ".join(sorted(builtin))))
    if not user and not builtin:
        lines.append("No guides yet.")
    rows.append([B("➕ Add / Replace Guide", callback_data="guide:add")])
    rows.append([B("◀️ Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit)


async def handle_guide_text(update, context, text):
    lines = [x.rstrip() for x in text.strip().splitlines() if x.strip()]
    if len(lines) < 2:
        await reply(update, "❌ Send the site on the first line and the steps below it, for example:\n\n"
                    + GUIDE_EXAMPLE, kind="prompt")
        return
    first = lines[0].strip()
    domain = domain_of(first if "://" in first else "https://" + first)
    if not domain or "." not in domain:
        await reply(update, "❌ The first line must be the site, e.g. <code>example.com</code>", kind="prompt")
        return
    guides = store.get("site_guides") or {}
    guides[domain] = "\n".join(lines[1:])
    store.set("site_guides", guides)
    context.user_data["await"] = None
    await show_guide_menu(update, context, edit=False)
    await reply(update, f"✅ Guide saved for <b>{esc(domain)}</b>.", kind="temp")


# ---------------------------------------------------------------- auto Gmail OTP menu

GMAIL_OTP_SET_PROMPT = (
    "📬 <b>Connect Gmail for Auto OTP</b>\n"
    "Send your <b>Gmail address</b> and <b>16-character App Password</b> on 2 lines:\n\n"
    "<code>mygmail@gmail.com\nabcd efgh ijkl mnop</code>\n\n"
    "<b>How to get an App Password (1 minute):</b>\n"
    "1. Open <code>myaccount.google.com/security</code> and turn on <b>2-Step Verification</b>.\n"
    "2. Open <code>myaccount.google.com/apppasswords</code>, create a new app name (e.g. Bot), and copy the 16-letter password.\n"
    "<i>Your message is deleted immediately after saving.</i>"
)


async def show_gmail_otp_menu(update, context, edit=True):
    s = store.load()
    addr = (s.get("gmail_address") or "").strip()
    has_pwd = bool((s.get("gmail_app_password") or "").strip())
    enabled = bool(s.get("gmail_auto_otp", True))
    configured = bool(addr and has_pwd)
    lines = [
        "📬 <b>Auto Gmail OTP Reader</b>",
        f"Gmail: <code>{esc(addr) if addr else 'Not set'}</code>",
        f"App Password: <b>{'✅ Saved' if has_pwd else '❌ Not set'}</b>",
        f"Auto-read codes: <b>{'✅ On' if (configured and enabled) else ('⏸ Off' if configured else '❌ Not configured')}</b>",
        "",
        "<i>When a site sends a verification code, the bot searches this Gmail inbox automatically for up to 45s and enters the 6-digit code for you (falls back to asking you in Telegram if not found).</i>",
    ]
    rows = [
        [B("✏️ Change Gmail / App Password" if configured else "➕ Connect Gmail (App Password)", callback_data="gmailotp:set")]
    ]
    if configured:
        rows.append([
            B(f"🔄 Auto OTP: {'On' if enabled else 'Off'}", callback_data="gmailotp:toggle"),
            B("🧪 Test Login", callback_data="gmailotp:test"),
        ])
        rows.append([B("🗑 Remove Gmail", callback_data="gmailotp:del")])
    rows.append([B("◀️ Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit=edit)


async def handle_gmail_otp_text(update, context, text: str):
    try:
        await update.message.delete()
    except BadRequest:
        pass
    lines = [x.strip() for x in text.strip().splitlines() if x.strip()]
    addr, pwd = "", ""
    if len(lines) >= 2:
        addr, pwd = lines[0], lines[1]
    elif "|" in text:
        parts = [x.strip() for x in text.split("|", 1)]
        addr, pwd = parts[0], parts[1]
    else:
        parts = text.strip().split(None, 1)
        if len(parts) == 2:
            addr, pwd = parts[0], parts[1]
    addr = re.sub(r"^(gmail|email)\s*[:：]\s*", "", addr, flags=re.I).strip()
    pwd = re.sub(r"^(app\s*password|password|pass)\s*[:：]\s*", "", pwd, flags=re.I).strip()
    if not EMAIL_RE.match(addr) or len(re.sub(r"\s+", "", pwd)) < 8:
        await reply(
            update,
            "❌ Please send a valid Gmail address and 16-character App Password on 2 lines.\n\n" + GMAIL_OTP_SET_PROMPT,
            M([[B("◀️ Back", callback_data="gmailotp:menu")]]),
            kind="prompt",
        )
        return
    await reply(update, "🧪 Testing Gmail IMAP connection…", kind="temp")
    ok, msg = await imap_otp.test_connection(addr, pwd)
    if not ok:
        await reply(
            update,
            f"❌ {esc(msg)}\n\nMake sure 2-Step Verification is on and you used a Google <b>App Password</b> (not your normal Gmail password).",
            M([[B("🔄 Try Again", callback_data="gmailotp:set")], [B("◀️ Back", callback_data="gmailotp:menu")]]),
        )
        return
    context.user_data["await"] = None
    store.set("gmail_address", addr)
    store.set("gmail_app_password", re.sub(r"\s+", "", pwd))
    store.set("gmail_auto_otp", True)
    await reply(update, f"✅ {esc(msg)} Auto Gmail OTP is now ON.", kind="temp")
    await show_gmail_otp_menu(update, context, edit=False)


# ---------------------------------------------------------------- backup emails menu

EMAIL_ADD_PROMPT = (
    "📧 <b>Add Backup Emails</b>\n"
    "Send a <b>.txt / .csv file</b> containing emails, OR paste them directly as text (one per line).\n\n"
    "• Duplicate emails are skipped automatically.\n"
    "• Used emails are never reused."
)

EMAIL_REM_PROMPT = (
    "🗑 <b>Remove Backup Emails</b>\n"
    "Send a <b>.txt / .csv file</b> or paste the email(s) you want to remove."
)


async def maybe_alert_low_emails(bot, chat_id: int, remaining: int):
    """Automatically alert the user when 3 unused emails remain (or 0 left)."""
    kb = M([[B("➕ Add Emails", callback_data="email:add")], [B("📧 Backup Emails", callback_data="email:menu")]])
    if remaining == 3:
        await bot.send_message(
            chat_id,
            "⚠️ <b>ইমেইল অ্যালার্ট!</b>\n"
            "আপনার ব্যাকআপ লিস্টে আর মাত্র <b>৩টি</b> ইমেইল বাকি আছে। অনুগ্রহ করে নতুন ইমেইল যুক্ত করুন।",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
    elif remaining == 0:
        await bot.send_message(
            chat_id,
            "🚨 <b>ব্যাকআপ ইমেইল শেষ!</b>\n"
            "আপনার ব্যাকআপ লিস্টের সব ইমেইল ব্যবহার হয়ে গেছে। নতুন ইমেইল যুক্ত করুন।",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )


_FIELD_LABELS = {
    "name": "Full Name (e.g. John Smith)",
    "dob": "Date of Birth (e.g. 1998-05-14)",
    "gender": "Gender (e.g. Male / Female)",
    "password": "Password",
    "username": "Username",
    "phone": "Phone Number",
    "referral_code": "Referral Code",
    "id_photo": "ID Photo (from saved pool or upload)",
    "card": "Virtual Card (from saved pool or enter)",
}


def _recipe_req_fields(rec: dict | None) -> list[str]:
    if not rec:
        return []
    rf = list(rec.get("required_fields") or [])
    if not rf:
        rf = store.infer_recipe_fields(rec.get("instructions", ""), rec.get("ai_plan", ""))
    return rf


def _fill_auto_saved_data(
    su_data: dict,
    s_now: dict,
    *,
    domain: str = "",
    required_fields: list[str] | None = None,
    notes_out: list[str] | None = None,
):
    site_data, site_notes = store.get_site_last_details(domain) if domain else ({}, [])
    if site_data:
        su_data.update(site_data)
        if notes_out is not None and site_notes:
            for sn in site_notes:
                if sn not in notes_out:
                    notes_out.append(sn)
    else:
        su_data.update(s_now.get("last_profile") or {})
        last_ref = (s_now.get("last_referral") or "").strip()
        if last_ref and (required_fields is None or "referral_code" in required_fields):
            su_data["referral_code"] = last_ref

    need_card = (
        ("card" in required_fields)
        if required_fields is not None
        else (s_now.get("verify_method", "id_photo") == "card")
    )
    need_id = (
        ("id_photo" in required_fields)
        if required_fields is not None
        else (s_now.get("verify_method", "id_photo") == "id_photo")
    )
    if need_card:
        su_data.update(store.get_available_card(data=s_now) or {})
    if need_id:
        avail_id = store.get_available_id_photo(data=s_now)
        if avail_id:
            fp = store.id_photo_path(avail_id, data=s_now)
            if fp:
                su_data["id_photo"] = fp
                su_data["id_photo_id"] = avail_id["id"]
    pf.derive(su_data)


async def ask_recipe_details(update, context):
    su = context.user_data.get("su") or {}
    dom = su.get("recipe_domain") or domain_of(su.get("url") or "")
    req = list(su.get("required_fields") or [])
    text_fields = [f for f in req if f not in ("id_photo", "card")]
    site_data, _ = store.get_site_last_details(dom)
    context.user_data["await"] = "su_recipe_details"

    lines = [
        f"📚 <b>Recipe: {esc(dom)}</b>",
        f"📧 Email: <code>{esc(su.get('email', ''))}</code>",
        "",
    ]
    if text_fields:
        lines.append("📝 <b>Send the required details for this recipe:</b>")
        for f in text_fields:
            lines.append(f"• {esc(_FIELD_LABELS.get(f, f))}")
        lines.append("")
        lines.append("<i>You can send them in one message (one per line or comma-separated).</i>")
    else:
        lines.append("📝 Send any extra details/notes for this recipe, or tap Start below.")

    rows = []
    if site_data:
        rows.append([B(f"♻️ Use Last Saved ({dom[:18]})", callback_data="su:rec_last")])
    rows.append([B("⏭ Start Now", callback_data="su:rec_skip")])
    rows.append([B("❌ Cancel", callback_data="su:cancel")])
    await reply(update, "\n".join(lines), M(rows), kind="prompt")


async def handle_recipe_details_text(update, context, text: str):
    ud = context.user_data
    su = ud.get("su")
    if not su:
        await reply(update, "This sign up has expired. Please start again.", kb_main(_uid_of(update)))
        return
    req = list(su.get("required_fields") or [])
    raw = text.strip()
    if raw:
        parse_notes(su, raw)
        # Extract gender if mentioned directly (e.g. "Male" or "Female")
        m_g = re.search(r"\b(male|female|non-binary|other)\b", raw, re.I)
        if m_g and "gender" not in su["data"]:
            su["data"]["gender"] = m_g.group(1).capitalize()
        # Extract password if labeled or last token when password is required
        m_pw = re.search(r"(?:password|pass)\s*[:=]\s*([^\s,]+)", raw, re.I)
        if m_pw:
            su["data"]["password"] = m_pw.group(1).strip()
        elif "password" in req and "password" not in su["data"]:
            parts = [p.strip() for p in re.split(r"[,\n]+", raw) if p.strip()]
            if parts and not re.match(r"^(male|female|\d{4}-\d{2}-\d{2})$", parts[-1], re.I):
                if len(parts[-1]) >= 6 and " " not in parts[-1]:
                    su["data"]["password"] = parts[-1]
        if any(k in pf.SECRET_KEYS for k in su["data"]):
            try:
                await update.message.delete()
            except BadRequest:
                pass
    s_now = store.load()
    if "card" in req and not su["data"].get("card_number"):
        c = store.get_available_card(data=s_now)
        if c:
            su["data"].update(c)
        else:
            await ask_card(update, context)
            return
    if "id_photo" in req and not su["data"].get("id_photo"):
        avail_id = store.get_available_id_photo(data=s_now)
        if avail_id:
            fp = store.id_photo_path(avail_id, data=s_now)
            if fp:
                su["data"]["id_photo"] = fp
                su["data"]["id_photo_id"] = avail_id["id"]
        else:
            await ask_idphoto(update, context)
            return
    pf.derive(su["data"])
    await launch_job(update, context)


async def show_emails_menu(update, context, edit=True):
    st = store.email_stats()
    job = context.application.bot_data.get("job")
    cur_email = None
    if job and not job["task"].done():
        cur_email = job.get("email")
    upcoming = store.upcoming_emails(limit=3, current_email=cur_email)
    use_pool = bool(store.get("use_backup_emails"))
    lines = [
        "📧 <b>Backup Emails</b>",
        f"Mode: <b>{'✅ On (auto email + auto Gmail OTP)' if use_pool else '⏸ Off (ask new email & code manually)'}</b>",
        f"Ready (unused): <b>{st['unused']}</b> | Used: <b>{st['used']}</b> (✅ {st['completed']} completed, ❌ {st['incomplete']} incomplete)",
        "",
    ]
    if upcoming:
        lines.append("<b>Queue (showing next 3):</b>")
        for idx, (em, badge) in enumerate(upcoming, 1):
            lines.append(f"{idx}. <code>{esc(em)}</code> — {badge}")
    else:
        lines.append("<i>No unused emails in queue. Tap <b>Add Emails</b> to upload a file or paste emails.</i>")
    rows = [
        [B(f"🔄 Backup Emails: {'On' if use_pool else 'Off'}", callback_data="email:toggle")],
        [B("➕ Add Emails", callback_data="email:add"), B("🗑 Remove Emails", callback_data="email:rem")],
    ]
    if st["total"] > 0:
        rows.append([B("📄 Download Emails File", callback_data="email:download")])
    rows.append([B("◀️ Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit=edit)


async def send_emails_file(update, context):
    content = store.format_emails_export()
    if not content.strip():
        await reply(update, "📧 No backup emails saved yet.", kind="temp")
        return
    bio = io.BytesIO(content.encode("utf-8"))
    bio.name = "backup_emails.txt"
    st = store.email_stats()
    await update.get_bot().send_document(
        update.effective_chat.id,
        document=bio,
        filename="backup_emails.txt",
        caption=f"📧 Backup Emails ({st['unused']} unused, {st['completed']} completed, {st['incomplete']} incomplete)",
    )


async def _handle_emails_input(update, context, raw_text: str, mode: str):
    emails = store.extract_emails(raw_text)
    if not emails:
        prompt = EMAIL_ADD_PROMPT if mode == "add" else EMAIL_REM_PROMPT
        await reply(
            update,
            "❌ No valid email addresses found.\n\n" + prompt,
            M([[B("◀️ Back to Backup Emails", callback_data="email:menu")]]),
            kind="prompt",
        )
        return
    context.user_data["await"] = None
    if mode == "add":
        added, unused = store.add_emails(emails)
        skipped = len(emails) - added
        msg = f"✅ Added <b>{added}</b> email(s) to backup pool (<b>{unused}</b> ready)."
        if skipped:
            msg += f" <i>({skipped} duplicate skipped)</i>"
    else:
        removed, unused = store.remove_emails(emails)
        msg = f"🗑 Removed <b>{removed}</b> email(s) from backup pool (<b>{unused}</b> ready)."
    await reply(update, msg, kind="temp")
    await show_emails_menu(update, context, edit=False)


# ---------------------------------------------------------------- sign up flow

async def start_signup_flow(update, context, url: str | None = None, loop_count: int | None = None, use_pb: bool = False):
    job = context.application.bot_data.get("job")
    if job and not job["task"].done():
        await reply(update, "⏳ A sign up is already running. Please wait for it to finish, or /cancel", kind="temp")
        return
    if use_pb:
        pb_job = context.application.bot_data.get("pb_job")
        if pb_job and not pb_job["task"].done():
            await reply(update, "⏳ A My Browser task is already running. Stop it first before starting Sign Up.", kind="temp")
            return
    s = store.load()
    if use_pb:
        eff_key, eff_main, _ = pb.effective_ai_config()
        if not eff_key or not eff_main:
            await reply(update, "⚠️ Please set a Gemini API key and main model first.",
                        M([[B("🔑 Browser API Key", callback_data="pb:key:menu"), B("🤖 Browser Models", callback_data="pb:model:menu")]]))
            return
    else:
        if not s["gemini_api_key"] or not s["main_model"]:
            await reply(update, "⚠️ Please set your Gemini API key and main model first.",
                        M([[B("🔑 API Key", callback_data="key:menu"), B("🤖 Models", callback_data="model:menu")]]))
            return
    if loop_count is None:
        context.user_data["su_pending_url"] = url
        context.user_data["su_pending_use_pb"] = bool(use_pb)
        context.user_data["await"] = "su_loop_count"
        unused_cnt = store.email_stats().get("unused", 0) if s.get("use_backup_emails", True) else 0
        extra = (
            f"\n📧 Unused backup emails available: <b>{unused_cnt}</b>"
            if s.get("use_backup_emails", True)
            else "\n<i>Note: Backup Emails is Off (for >1 runs, turn Backup Emails On).</i>"
        )
        mode_head = "🖥️ <b>My Browser — New Sign Up</b>\n" if use_pb else ""
        mode_note = (
            "<i>Runs directly inside My Browser (with Live View) and keeps your browser open afterwards.</i>"
            if use_pb
            else "<i>Each run finishes (completed or error), closes the browser, and automatically starts the next with a new email.</i>"
        )
        await reply(
            update,
            f"{mode_head}🔁 <b>How many times should New Sign Up run?</b>\n\n"
            "Tap a number below or type any count (e.g. <code>20</code>).\n"
            + mode_note
            + extra,
            M([
                [B("1️⃣ 1 Time", callback_data="su:loop:1"), B("5️⃣ 5 Times", callback_data="su:loop:5")],
                [B("🔟 10 Times", callback_data="su:loop:10"), B("🔁 20 Times", callback_data="su:loop:20")],
                [B("❌ Cancel", callback_data="su:cancel")],
            ]),
            kind="prompt",
        )
        return
    loop_count = max(1, min(int(loop_count), 100))
    if loop_count > 1 and not s.get("use_backup_emails", True):
        context.user_data["su_pending_url"] = url
        context.user_data["su_pending_loop"] = loop_count
        context.user_data["su_pending_use_pb"] = bool(use_pb)
        await reply(
            update,
            f"⚠️ <b>Backup Emails is Off</b>\n\nTo run <b>{loop_count} times</b> automatically, Backup Emails must be <b>On</b>.",
            M([
                [B("🔄 Turn On Backup Emails & Continue", callback_data="su:loop_enable_emails")],
                [B("1️⃣ Run 1 Time Instead", callback_data="su:loop:1")],
                [B("❌ Cancel", callback_data="su:cancel")],
            ]),
            kind="prompt",
        )
        return
    context.user_data.pop("su_pending_url", None)
    context.user_data.pop("su_pending_loop", None)
    context.user_data.pop("su_pending_use_pb", None)
    act_rec = store.get_active_recipe() if s.get("use_recipes", True) else None
    rec_dom = (act_rec or {}).get("domain", "")
    rec_fields = _recipe_req_fields(act_rec)
    if act_rec and not url:
        url = (act_rec.get("start_url") or f"https://{rec_dom}").strip()

    context.user_data["su"] = {
        "url": None, "email": None, "notes": [], "data": {}, "hint": None,
        "loop_total": loop_count, "recipe_domain": rec_dom, "required_fields": rec_fields,
        "use_pb": bool(use_pb),
    }
    if url:
        store.set("last_url", url)
        context.user_data["su"]["url"] = url
        next_em, rem = store.pop_next_email() if s.get("use_backup_emails", True) else (None, -1)
        if next_em:
            context.user_data["su"]["email"] = next_em
            context.user_data["su"]["from_pool"] = True
            await maybe_alert_low_emails(update.get_bot(), update.effective_chat.id, rem)
            if s.get("auto_saved_details"):
                _fill_auto_saved_data(
                    context.user_data["su"]["data"], s,
                    domain=rec_dom,
                    required_fields=rec_fields if act_rec else None,
                    notes_out=context.user_data["su"]["notes"],
                )
                await launch_job(update, context)
            elif act_rec:
                await reply(update, f"📧 Using backup email: <code>{esc(next_em)}</code>", kind="temp")
                await ask_recipe_details(update, context)
            else:
                await reply(update, f"📧 Using backup email: <code>{esc(next_em)}</code>", kind="temp")
                await ask_profile(update, context)
        else:
            context.user_data["await"] = "su_email"
            head_txt = f"📚 <b>Active Recipe:</b> <code>{esc(rec_dom)}</code>\n🔗 Site: {esc(url)}" if act_rec else f"🔗 Site: {esc(url)}"
            await reply(update, f"{head_txt}\n\n📧 Send the email address to sign up with.", kind="prompt")
    elif s.get("auto_saved_details") and (s.get("last_url") or "").strip():
        last_url = s["last_url"].strip()
        context.user_data["su"]["url"] = last_url
        next_em, rem = store.pop_next_email() if s.get("use_backup_emails", True) else (None, -1)
        if next_em:
            context.user_data["su"]["email"] = next_em
            context.user_data["su"]["from_pool"] = True
            await maybe_alert_low_emails(update.get_bot(), update.effective_chat.id, rem)
            _fill_auto_saved_data(context.user_data["su"]["data"], s)
            await launch_job(update, context)
        else:
            context.user_data["await"] = "su_email"
            await reply(
                update,
                f"⚡ <b>Auto Saved Details is On</b>\n🔗 Site: {esc(last_url)}\n\n"
                + ("📧 Send the email address to start immediately (saved name, DOB, "
                   if not s.get("use_backup_emails", True)
                   else "📧 No unused backup emails left. Send an email address to start immediately (saved name, DOB, ")
                + f"{'ID photo' if s.get('verify_method', 'id_photo') == 'id_photo' else 'virtual card'} "
                + "&amp; referral will be used automatically).",
                M([[B("🔗 Change Site Link", callback_data="su:change_url")], [B("➕ Add Backup Emails", callback_data="email:add")]]),
                kind="prompt",
            )
    else:
        context.user_data["await"] = "su_url"
        await reply(update, "🔗 Send the link of the site to sign up on.\n"
                            "<i>The sign up page link works best.</i>", kind="prompt")


def normalize_url(text: str) -> str | None:
    text = text.strip()
    if " " in text or "." not in text:
        return None
    if not re.match(r"^https?://", text, re.I):
        text = "https://" + text
    return text


# ---------------------------------------------------------------- age verification mode menu

async def show_verify_menu(update, context, edit=True):
    s = store.load()
    vm = s.get("verify_method", "id_photo")
    if vm not in ("id_photo", "card"):
        vm = "id_photo"
    photos = store.list_id_photos(s)
    p_ready = sum(1 for x in photos if store.id_photo_cooldown_remaining(x, s) == 0)
    cards = store.list_cards(s)
    c_ready = sum(1 for c in cards if store.card_cooldown_remaining(c, s) == 0)
    lines = [
        "🛡 <b>Age Verification Method</b>",
        f"Active method: <b>{'🪪 ID Photo' if vm == 'id_photo' else '💳 Virtual Card'}</b>",
        "",
        f"🪪 <b>ID Photos:</b> {p_ready}/{len(photos)} ready (5-day fail cooldown, max 3 tries)",
        f"💳 <b>Virtual Cards:</b> {c_ready}/{len(cards)} ready (10-day fail cooldown, max 3 tries)",
        "",
        "<i>Choose which method the bot uses on every sign up (works with Auto Saved Details and separate saved recipes for each mode).</i>",
    ]
    rows = [
        [
            B("✅ Active: 🪪 ID Photo" if vm == "id_photo" else "🪪 Use ID Photo", callback_data="verify:set:id_photo"),
            B("📂 Manage ID Photos", callback_data="idphoto:menu"),
        ],
        [
            B("✅ Active: 💳 Virtual Card" if vm == "card" else "💳 Use Virtual Card", callback_data="verify:set:card"),
            B("📂 Manage Cards", callback_data="card:menu"),
        ],
        [B("◀️ Main Menu", callback_data="menu")],
    ]
    await reply(update, "\n".join(lines), M(rows), edit=edit)


# ---------------------------------------------------------------- backup cards menu

CARDS_ADD_PROMPT = (
    "💳 <b>Add Backup Card(s)</b>\n"
    "Send <b>one or multiple cards</b> at once in either format:\n\n"
    "<b>Compact (one per line — best for multiple):</b>\n"
    "<code>4111111111111111|08/28|123|10001\n"
    "5200000000000002|11/27|456|90001</code>\n\n"
    "<b>Or labeled (separate multiple cards with a blank line):</b>\n"
    "<code>Card number: 4111111111111111\n"
    "Expiry: 08/28\n"
    "CVV: 123\n"
    "ZIP code: 10001</code>\n\n"
    "• Failed cards stay saved on a <b>10-day cooldown</b> and the bot auto-switches to the next ready card.\n"
    "• Your message is deleted immediately after it is read."
)


def parse_cards_bulk(text: str) -> list[dict]:
    """Parse one or multiple cards from compact (num|MM/YY|cvv|zip) or labeled blocks."""
    out: list[dict] = []
    labeled_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            labeled_lines.append("")
            continue
        if "|" in line and ":" not in line:
            parts = [x.strip() for x in line.split("|")]
            if len(parts) >= 3:
                num = re.sub(r"\D", "", parts[0])
                exp = parts[1]
                cvv = re.sub(r"\D", "", parts[2])
                zip_c = parts[3].strip() if len(parts) >= 4 else ""
                if len(num) >= 12 and pf.parse_card_expiry(exp):
                    c = {"card_number": num, "card_expiry": exp, "card_cvv": cvv}
                    if zip_c:
                        c["zip_code"] = zip_c
                    out.append(c)
                    continue
        labeled_lines.append(raw_line)
    blocks: list[list[str]] = []
    cur: list[str] = []
    for line in labeled_lines:
        s = line.strip()
        if not s:
            if cur:
                blocks.append(cur)
                cur = []
            continue
        if cur and re.match(r"^(card\s*number|card|cc|number)\s*[:：]", s, re.I):
            blocks.append(cur)
            cur = [line]
        else:
            cur.append(line)
    if cur:
        blocks.append(cur)
    for blk in blocks:
        fields, _ = parse_fields("\n".join(blk))
        cf = {k: v for k, v in fields.items() if k in CARD_FIELDS}
        if not cf.get("card_expiry") and cf.get("card_exp_month") and cf.get("card_exp_year"):
            cf["card_expiry"] = f"{cf['card_exp_month']}/{cf['card_exp_year']}"
        num = re.sub(r"\D", "", str(cf.get("card_number") or ""))
        if len(num) >= 12:
            if cf.get("card_expiry") and not pf.parse_card_expiry(cf["card_expiry"]):
                continue
            cf["card_number"] = num
            out.append({k: v for k, v in cf.items() if k in ("card_number", "card_expiry", "card_cvv", "zip_code")})
    return out


async def show_cards_menu(update, context, edit=True):
    s = store.load()
    cards = store.list_cards(s)
    now = time.time()
    active_k = store.card_key(s.get("last_card") or {})
    ready_cnt = sum(1 for c in cards if store.card_cooldown_remaining(c, s, now) == 0)
    cd_cnt = len(cards) - ready_cnt
    lines = [
        "💳 <b>Backup Cards</b>",
        f"Saved: <b>{len(cards)}</b> ({ready_cnt} ready, {cd_cnt} on 10-day cooldown)",
        "<i>If a card fails on Confirm, it stays saved on a 10-day cooldown and the bot switches to the next ready card automatically.</i>",
    ]
    rows = []
    if cards:
        lines.append("")
        for i, c in enumerate(cards):
            ck = store.card_key(c)
            rem = store.card_cooldown_remaining(ck, s, now)
            bits = [pf.mask_card(c.get("card_number", ""))]
            if c.get("card_expiry"):
                bits.append(c["card_expiry"])
            if c.get("zip_code"):
                bits.append(f"ZIP {c['zip_code']}")
            info = " · ".join(bits)
            if rem > 0:
                status = f"⏳ {fmt_cooldown(rem)}"
                row = [
                    B(f"🔓 Reset #{i + 1}", callback_data=f"card:clearcd:{i}"),
                    B(f"🗑 Delete #{i + 1}", callback_data=f"card:del:{i}"),
                ]
            elif ck == active_k:
                status = "✅ Active"
                row = [B(f"🗑 Delete #{i + 1}", callback_data=f"card:del:{i}")]
            else:
                status = "🟢 Ready"
                row = [
                    B(f"✅ Use #{i + 1}", callback_data=f"card:use:{i}"),
                    B(f"🗑 Delete #{i + 1}", callback_data=f"card:del:{i}"),
                ]
            lines.append(f"{i + 1}. <code>{esc(info)}</code> — {status}")
            rows.append(row)
    else:
        lines.append("\nNo cards saved yet. Tap <b>Add Card(s)</b> to add your primary and backup cards.")
    if cd_cnt > 0:
        rows.append([B(f"🔓 Reset All Cooldowns ({cd_cnt})", callback_data="card:clearall")])
    rows.append([B("➕ Add Card(s)", callback_data="card:add")])
    if verify_method_active() != "card":
        rows.append([B("✅ Use Virtual Card for Sign Ups", callback_data="verify:set:card")])
    rows.append([B("◀️ Verify Menu", callback_data="verify:menu"), B("🏠 Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit=edit)


async def handle_cards_add_text(update, context, text):
    try:
        await update.message.delete()
    except BadRequest:
        pass
    cards = parse_cards_bulk(text)
    if not cards:
        await reply(
            update,
            "❌ No valid cards recognized. Use <code>4111111111111111|08/28|123|10001</code> (one per line) "
            "or labeled <code>Card number / Expiry / CVV / ZIP code</code>.",
            M([[B("◀️ Back to Cards", callback_data="card:menu")]]),
            kind="prompt",
        )
        return
    added, updated = 0, 0
    for c in cards:
        is_new, _ = store.add_card(c)
        if is_new:
            added += 1
        else:
            updated += 1
    context.user_data["await"] = None
    msg_parts = []
    if added:
        msg_parts.append(f"{added} added")
    if updated:
        msg_parts.append(f"{updated} updated")
    await reply(update, f"✅ Cards saved ({', '.join(msg_parts)}).", kind="temp")
    await show_cards_menu(update, context, edit=False)


# ---------------------------------------------------------------- backup ID photos menu

IDPHOTO_ADD_PROMPT = (
    "🪪 <b>Add Backup ID Photo(s)</b>\n"
    "Send <b>one or multiple ID photos</b> here (as photos or image files).\n\n"
    "• Each photo is saved to your backup pool and uploaded into <b>both</b> slots automatically.\n"
    "• If a photo fails age confirmation, it goes on a <b>5-day cooldown</b> and the bot retries with the next ready photo (up to 3 tries).\n"
    "• When you finish sending photos, tap <b>Done</b> below."
)


async def show_idphoto_menu(update, context, edit=True):
    s = store.load()
    photos = store.list_id_photos(s)
    now = time.time()
    active_id = str(s.get("active_id_photo") or "")
    ready_cnt = sum(1 for x in photos if store.id_photo_cooldown_remaining(x, s, now) == 0)
    cd_cnt = len(photos) - ready_cnt
    lines = [
        "🪪 <b>Backup ID Photos</b>",
        f"Saved: <b>{len(photos)}</b> ({ready_cnt} ready, {cd_cnt} on 5-day cooldown)",
        "<i>Failed photos stay saved on a 5-day cooldown (auto-resets on day 6, or reset manually anytime). Up to 3 tries per sign up.</i>",
    ]
    rows = []
    if photos:
        lines.append("")
        for i, item in enumerate(photos):
            pid = item["id"]
            rem = store.id_photo_cooldown_remaining(pid, s, now)
            added = item.get("added_at") or ""
            label = f"ID Photo #{i + 1}" + (f" ({added})" if added else "")
            if rem > 0:
                status = f"⏳ Cooldown ({fmt_cooldown(rem)})"
                row = [
                    B(f"👁 #{i + 1}", callback_data=f"idphoto:view:{i}"),
                    B(f"🔓 Reset #{i + 1}", callback_data=f"idphoto:clearcd:{i}"),
                    B(f"🗑 Del #{i + 1}", callback_data=f"idphoto:del:{i}"),
                ]
            elif pid == active_id:
                status = "✅ Active"
                row = [
                    B(f"👁 #{i + 1}", callback_data=f"idphoto:view:{i}"),
                    B(f"🗑 Del #{i + 1}", callback_data=f"idphoto:del:{i}"),
                ]
            else:
                status = "🟢 Ready (backup)"
                row = [
                    B(f"✅ Use #{i + 1}", callback_data=f"idphoto:use:{i}"),
                    B(f"👁 #{i + 1}", callback_data=f"idphoto:view:{i}"),
                    B(f"🗑 Del #{i + 1}", callback_data=f"idphoto:del:{i}"),
                ]
            lines.append(f"{i + 1}. <b>{esc(label)}</b> — {status}")
            rows.append(row)
    else:
        lines.append("\nNo ID photos saved yet. Tap <b>Add ID Photo(s)</b> to add your primary and backup photos.")
    if cd_cnt > 0:
        rows.append([B(f"🔓 Reset All Cooldowns ({cd_cnt})", callback_data="idphoto:clearall")])
    rows.append([B("➕ Add ID Photo(s)", callback_data="idphoto:add")])
    if verify_method_active() != "id_photo":
        rows.append([B("✅ Use ID Photo for Sign Ups", callback_data="verify:set:id_photo")])
    rows.append([B("◀️ Verify Menu", callback_data="verify:menu"), B("🏠 Main Menu", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit=edit)


async def show_ready(update, context):
    su = context.user_data["su"]
    d = su["data"]
    name = d.get("name") or " ".join(x for x in (d.get("first_name"), d.get("last_name")) if x)
    vm = verify_method_active()
    if vm == "card":
        verify_line = "💳 Card: Ask when needed"
        if d.get("card_number"):
            bits = [pf.mask_card(d["card_number"])]
            if d.get("card_expiry"):
                bits.append(d["card_expiry"])
            if d.get("zip_code"):
                bits.append(f"ZIP {d['zip_code']}")
            backups = sum(
                1 for c in store.list_cards()
                if store.card_key(c) != store.card_key(d["card_number"]) and store.card_cooldown_remaining(c) == 0
            )
            card_txt = ", ".join(bits) + (f" (+{backups} backup{'s' if backups != 1 else ''})" if backups else "")
            verify_line = f"💳 Card: {esc(card_txt)}"
    else:
        id_txt = "Skip / Ask when needed"
        if d.get("id_photo"):
            cur_pid = d.get("id_photo_id") or ""
            backups = sum(
                1 for x in store.list_id_photos()
                if x["id"] != cur_pid and store.id_photo_cooldown_remaining(x) == 0
            )
            id_txt = "Ready ✅" + (f" (+{backups} backup{'s' if backups != 1 else ''})" if backups else "")
        verify_line = f"🪪 ID Photo: {esc(id_txt)}"
    text = ("🧾 <b>Ready to Start</b>\n"
            f"🔗 {esc(su['url'])}\n📧 {esc(su['email'])}\n"
            f"👤 Name: {esc(name) or 'Ask when needed'}\n"
            f"🎂 Date of birth: {esc(d.get('dob')) or 'Ask when needed'}\n"
            f"🔐 Password: {'Provided' if d.get('password') else 'Ask when needed'}\n"
            f"🛡 Mode: {'🪪 ID Photo' if vm == 'id_photo' else '💳 Virtual Card'}\n"
            f"{verify_line}\n"
            f"🎁 Referral code: {esc(d.get('referral_code')) or 'Skip (none)'}\n"
            f"📝 Instructions: {esc(' / '.join(su['notes'])) or 'None'}\n"
            f"🖼 Reference screenshot: {'Attached' if su['hint'] else 'None'}\n\n"
            "Optionally send extra instructions or a reference screenshot now, then tap Start.")
    await reply(update, text, M([[B("▶️ Start", callback_data="su:start")],
                                 [B("❌ Cancel", callback_data="su:cancel")]]))


def parse_fields(text: str) -> tuple[dict, list]:
    """Split 'Key: value' lines into profile fields; everything else is a free-text note."""
    fields, notes = {}, []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^([^:：]{1,25})\s*[:：]\s*(.+)$", line)
        key = pf.norm_key(m.group(1)) if m else None
        if key in PROFILE_FIELDS:
            fields[key] = m.group(2).strip()
        else:
            notes.append(line)
    return fields, notes


def parse_notes(su: dict, text: str):
    fields, notes = parse_fields(text)
    su["data"].update(fields)
    su["notes"] += notes


async def ask_profile(update, context):
    context.user_data["await"] = "su_profile"
    last = store.get("last_profile") or {}
    rows = []
    if last.get("first_name") or last.get("dob"):
        summary = " ".join(x for x in (last.get("first_name"), last.get("last_name")) if x)
        if last.get("dob"):
            summary += f", {last['dob']}"
        rows.append([B(f"♻️ Use last details ({summary[:40]})", callback_data="su:profile_last")])
    rows.append([B("⏭ Skip", callback_data="su:profile_skip")])
    await reply(update, PROFILE_PROMPT, M(rows), kind="prompt")


async def handle_profile_text(update, context, text):
    su = context.user_data["su"]
    fields, notes = parse_fields(text)
    try:
        await update.message.delete()
    except BadRequest:
        pass
    if not fields:
        await reply(update, "❌ No details were recognized. Please use this format:\n\n"
                            "<code>First name: John\nLast name: Smith\nDate of birth: 15/08/1998</code>",
                    M([[B("⏭ Skip", callback_data="su:profile_skip")]]), kind="prompt")
        return
    if "dob" in fields and not pf.parse_dob(fields["dob"]):
        await reply(update, "❌ The date of birth was not recognized.\n"
                            "Please send the details again using <b>DD/MM/YYYY</b>, for example "
                            "<code>Date of birth: 15/08/1998</code>",
                    M([[B("⏭ Skip", callback_data="su:profile_skip")]]), kind="prompt")
        return
    if "dob" in fields:
        d, mth, y = pf.parse_dob(fields["dob"])
        fields["dob"] = f"{d:02d}/{mth:02d}/{y}"
    su["data"].update(fields)
    su["notes"] += notes
    store.set("last_profile", {k: v for k, v in su["data"].items() if k in ("first_name", "last_name", "name", "dob")})
    if any(k in su["data"] for k in CARD_FIELDS):
        pf.derive(su["data"])
        c_obj = {k: v for k, v in su["data"].items()
                 if k in ("card_number", "card_expiry", "card_cvv", "zip_code")}
        store.set("last_card", c_obj)
        store.add_card(c_obj)
    if su["data"].get("referral_code"):
        store.set("last_referral", su["data"]["referral_code"])
    if verify_method_active() == "card":
        if any(k in su["data"] for k in CARD_FIELDS):
            if su["data"].get("referral_code"):
                context.user_data["await"] = "su_notes"
                await show_ready(update, context)
            else:
                await ask_referral(update, context)
        else:
            await ask_card(update, context)
    else:
        await ask_idphoto(update, context)


async def ask_idphoto(update, context):
    context.user_data["await"] = "su_idphoto"
    avail = store.get_available_id_photo()
    rows = []
    if avail:
        ready_cnt = sum(1 for x in store.list_id_photos() if store.id_photo_cooldown_remaining(x) == 0)
        rows.append([B(f"♻️ Use ready ID photo ({ready_cnt} ready)", callback_data="su:idphoto_last")])
    rows.append([B("⏭ Skip", callback_data="su:idphoto_skip")])
    await reply(update, ID_PHOTO_PROMPT, M(rows), kind="prompt")


async def ask_card(update, context):
    context.user_data["await"] = "su_card"
    avail = store.get_available_card() or {}
    rows = []
    if avail.get("card_number"):
        parts = [pf.mask_card(avail["card_number"])]
        if avail.get("card_expiry"):
            parts.append(avail["card_expiry"])
        if avail.get("zip_code"):
            parts.append(f"ZIP {avail['zip_code']}")
        summary = ", ".join(parts)
        rows.append([B(f"♻️ Use ready card ({summary[:38]})", callback_data="su:card_last")])
    rows.append([B("⏭ Skip", callback_data="su:card_skip")])
    await reply(update, CARD_PROMPT, M(rows), kind="prompt")


async def handle_card_text(update, context, text):
    su = context.user_data["su"]
    fields, notes = parse_fields(text)
    try:
        await update.message.delete()
    except BadRequest:
        pass
    card_fields = {k: v for k, v in fields.items() if k in CARD_FIELDS}
    if not card_fields:
        await reply(update, "❌ No card details were recognized. Please use this format:\n\n"
                            "<code>Card number: 4111111111111111\nExpiry: 08/28\nCVV: 123\nZIP code: 10001</code>",
                    M([[B("⏭ Skip", callback_data="su:card_skip")]]), kind="prompt")
        return
    if not card_fields.get("card_expiry") and card_fields.get("card_exp_month") and card_fields.get("card_exp_year"):
        card_fields["card_expiry"] = f"{card_fields['card_exp_month']}/{card_fields['card_exp_year']}"
    if "card_expiry" in card_fields and not pf.parse_card_expiry(card_fields["card_expiry"]):
        await reply(update, "❌ The expiry date was not recognized.\n"
                            "Please send the details again using <b>MM/YY</b>, for example <code>Expiry: 08/28</code>",
                    M([[B("⏭ Skip", callback_data="su:card_skip")]]), kind="prompt")
        return
    su["data"].update(card_fields)
    pf.derive(su["data"])
    su["notes"] += notes
    c_obj = {k: v for k, v in su["data"].items()
             if k in ("card_number", "card_expiry", "card_cvv", "zip_code")}
    store.set("last_card", c_obj)
    store.add_card(c_obj)
    await ask_referral(update, context)


async def ask_referral(update, context):
    context.user_data["await"] = "su_referral"
    last_ref = (store.get("last_referral") or "").strip()
    rows = []
    if last_ref:
        rows.append([B(f"♻️ Use last code ({last_ref[:30]})", callback_data="su:ref_last")])
    rows.append([B("⏭ Skip", callback_data="su:ref_skip")])
    await reply(update, REFERRAL_PROMPT, M(rows), kind="prompt")


async def handle_referral_text(update, context, text):
    su = context.user_data["su"]
    fields, notes = parse_fields(text)
    code = (fields.get("referral_code") or text.strip()).strip()
    if not code:
        await reply(update, "❌ Please send a valid referral code, or tap Skip.",
                    M([[B("⏭ Skip", callback_data="su:ref_skip")]]), kind="prompt")
        return
    su["data"]["referral_code"] = code
    store.set("last_referral", code)
    context.user_data["await"] = "su_notes"
    await show_ready(update, context)


async def launch_job(update, context):
    su = context.user_data.pop("su", None)
    context.user_data["await"] = None
    if not su or not su.get("url") or not su.get("email"):
        await reply(update, "Some details are missing. Please start again from 🚀 New Sign Up.", kb_main(_uid_of(update)))
        return
    rec_dom = su.get("recipe_domain") or domain_of(su["url"])
    store.save_site_last_details(rec_dom, su.get("data") or {}, su.get("notes") or [])
    app = context.application
    chat_id = update.effective_chat.id
    loop_total = max(1, int(su.get("loop_total") or 1))
    job = {"future": None, "secret": False, "log": [], "msg": None, "chat_id": chat_id, "email": su["email"]}
    if loop_total <= 1:
        job["task"] = app.create_task(run_job(app, job, su))
    else:
        job["task"] = app.create_task(run_loop_jobs(app, chat_id, su, loop_total))
    app.bot_data["job"] = job


async def run_loop_jobs(app: Application, chat_id: int, first_su: dict, loop_total: int):
    bot = app.bot
    ok_count = 0
    fail_count = 0
    done_count = 0
    stop_reason = ""
    template_data = dict(first_su.get("data") or {})
    template_notes = list(first_su.get("notes") or [])
    template_hint = first_su.get("hint")
    template_url = first_su["url"]
    cur_su = first_su

    try:
        for run_idx in range(1, loop_total + 1):
            if run_idx > 1:
                await asyncio.sleep(2.5)
                s_next = store.load()
                if not s_next.get("use_backup_emails", True):
                    stop_reason = "Backup Emails was turned Off."
                    break
                next_em, rem = store.pop_next_email()
                if not next_em:
                    stop_reason = "No unused backup emails left."
                    break
                await maybe_alert_low_emails(bot, chat_id, rem)
                s_next = store.load()
                d_next = dict(template_data)
                notes_next = list(template_notes)
                if s_next.get("auto_saved_details"):
                    _fill_auto_saved_data(
                        d_next, s_next,
                        domain=first_su.get("recipe_domain") or domain_of(template_url),
                        required_fields=first_su.get("required_fields") or None,
                        notes_out=notes_next,
                    )
                cur_su = {
                    "url": template_url,
                    "email": next_em,
                    "from_pool": True,
                    "notes": notes_next,
                    "data": d_next,
                    "hint": template_hint,
                    "loop_total": loop_total,
                    "use_pb": bool(first_su.get("use_pb")),
                }

            cur_job = {
                "task": asyncio.current_task(),
                "future": None,
                "secret": False,
                "log": [],
                "msg": None,
                "chat_id": chat_id,
                "email": cur_su["email"],
            }
            app.bot_data["job"] = cur_job
            outcome = await run_job(app, cur_job, cur_su, run_index=run_idx, run_total=loop_total)
            done_count += 1
            if outcome == "ok":
                ok_count += 1
            else:
                fail_count += 1
            if outcome == "stop_loop":
                stop_reason = "Stopped because no working proxy/connection was available."
                break
    except asyncio.CancelledError:
        raise

    summary = (
        f"🏁 <b>Loop Sign Up Finished</b>\n"
        f"📊 Runs: <b>{done_count}/{loop_total}</b>\n"
        f"✅ Completed: <b>{ok_count}</b> | ❌ Failed/Error: <b>{fail_count}</b>"
    )
    if stop_reason:
        summary += f"\nℹ️ {esc(stop_reason)}"
    end_kb = M([[B("🚀 New Sign Up (My Browser)", callback_data="pb:su:new")], [B("🖥️ My Browser", callback_data="pb:menu"), B("◀️ Main Menu", callback_data="menu")]]) if first_su.get("use_pb") else kb_main(chat_id)
    await bot.send_message(chat_id, summary, parse_mode=ParseMode.HTML, reply_markup=end_kb)


async def run_job(app: Application, job: dict, su: dict, *, run_index: int = 1, run_total: int = 1) -> str:
    bot = app.bot
    chat_id = job["chat_id"]
    domain = domain_of(su["url"])
    use_pb = bool(su.get("use_pb"))
    run_tag = f" ({run_index}/{run_total})" if run_total > 1 else ""
    pb_tag = " [My Browser]" if use_pb else ""
    await clear_screen(bot, chat_id)
    job["msg"] = await bot.send_message(
        chat_id, f"🚀 Starting sign up{pb_tag}{run_tag} on {esc(domain)}…\n📧 <code>{esc(su['email'])}</code>",
        parse_mode=ParseMode.HTML, reply_markup=kb_job(use_pb)
    )

    async def progress(text: str):
        job["log"] = (job["log"] + [text])[-8:]
        body = f"🚀 <b>{esc(domain)}{esc(pb_tag)}{esc(run_tag)}</b>\n\n" + "\n".join(esc(x) for x in job["log"])
        try:
            await job["msg"].edit_text(body, parse_mode=ParseMode.HTML, reply_markup=kb_job(use_pb))
        except BadRequest:
            pass
        except Exception:  # noqa: BLE001 - progress is best effort
            log.exception("progress edit failed")

    job_started_at = time.time()

    async def ask(question: str, secret: bool) -> str:
        q_str = str(question or "").strip()
        q_low = q_str.lower()
        is_code_ask = any(w in q_low for w in ("code", "otp", "verification"))
        if is_code_ask:
            s_otp = store.load()
            g_addr = (s_otp.get("gmail_address") or "").strip()
            g_pwd = (s_otp.get("gmail_app_password") or "").strip()
            if g_addr and g_pwd and s_otp.get("gmail_auto_otp", True) and s_otp.get("use_backup_emails", True):
                await progress(f"📬 Checking Gmail for code sent to {su['email']} (up to 45s)…")
                auto_code = await imap_otp.fetch_otp_code(
                    g_addr, g_pwd, su["email"], since_ts=job_started_at, timeout_seconds=45
                )
                if auto_code:
                    await progress(f"✅ Auto-fetched code from Gmail ({auto_code}) — continuing…")
                    return auto_code
                await progress("⚠️ Code not found in Gmail within 45s — asking in Telegram.")

        fut = asyncio.get_running_loop().create_future()
        job["future"], job["secret"] = fut, secret
        note = "\n<i>Your reply will be deleted after it is received.</i>" if secret else ""
        if is_code_ask and su["email"].lower() not in q_low:
            prompt_text = (
                f"❓ Please enter the 6-digit code sent to {esc(su['email'])}\n"
                f"Example: 482913{note}"
            )
        else:
            prompt_text = f"❓ {esc(q_str)}{note}"
        m = await bot.send_message(chat_id, prompt_text, parse_mode=ParseMode.HTML,
                                   reply_markup=kb_job(use_pb))
        job.setdefault("ask_ids", []).append(m.message_id)
        try:
            return await asyncio.wait_for(fut, ANSWER_TIMEOUT)
        except asyncio.TimeoutError:
            raise RuntimeError("No reply received within 10 minutes") from None
        finally:
            job["future"] = None

    used_proxy_raw = None
    try:
        proxy, info, direct_info = None, None, None
        if use_pb:
            await progress("🖥️ Connecting to My Browser session")
        else:
            await progress("🌐 Checking connection")
            try:
                raw, proxy, info, removed = await pick_working_proxy(app.bot_data["pw"], progress)
            except RuntimeError as e:
                await bot.send_message(chat_id, f"❌ {esc(e)}", parse_mode=ParseMode.HTML,
                                       reply_markup=M([[B("🌐 Proxy Menu", callback_data="proxy:menu")]]))
                return "stop_loop"
            if removed:
                await notify_removed(bot, [chat_id], removed, "dead or non-US before sign up")
            if proxy:
                num = store.get("proxies").index(raw) + 1
                where = ", ".join(x for x in ((info or {}).get("city"), (info or {}).get("country")) if x)
                await progress(f"🌐 Using proxy {num}: IP {(info or {}).get('ip', '?')}" + (f" ({where})" if where else ""))
                used_proxy_raw = raw
            else:
                try:
                    direct_info = await br.check_ip(app.bot_data["pw"], None, timeout_ms=8000)
                except Exception:  # noqa: BLE001
                    direct_info = None
                if direct_info and direct_info.get("ip"):
                    where = ", ".join(x for x in (direct_info.get("city"), direct_info.get("country")) if x)
                    await progress(
                        f"🏠 Direct connection: IP {direct_info.get('ip')}"
                        + (f" ({where})" if where else "")
                    )
                else:
                    await progress("🏠 Using direct connection (no proxy selected)")
        s = store.load()
        async def send_status_photo(photo_bytes: bytes, caption: str):
            try:
                await bot.send_photo(chat_id, photo_bytes, caption=caption[:1024])
            except Exception:  # noqa: BLE001
                pass

        tz_id = (info or {}).get("timezone") if proxy else (direct_info or {}).get("timezone")
        agent = SignupJob(
            app.bot_data["pw"], make_think(progress, use_pb=use_pb), ask, progress,
            url=su["url"], email=su["email"], data=su["data"], notes=" / ".join(su["notes"]),
            hint_image=su["hint"], proxy=proxy, headless=HEADLESS,
            use_recipes=s["use_recipes"], max_steps=MAX_STEPS,
            timezone_id=tz_id,
            notify_photo=send_status_photo,
            verify_method=s.get("verify_method", "id_photo"),
            fresh_profile=bool(s.get("pc_fresh_chrome_profile")),
            pc_browser=str(s.get("pc_browser") or "chrome"),
            use_pb=use_pb,
        )
        result = await agent.run()
        proxy_note = ""
        if used_proxy_raw:
            proxies_now = store.get("proxies") or []
            used_num = (proxies_now.index(used_proxy_raw) + 1) if used_proxy_raw in proxies_now else None
            store.set_proxy_cooldown(used_proxy_raw, PROXY_COOLDOWN_SECONDS)
            next_idx = store.next_available_proxy_index(after_raw=used_proxy_raw)
            cd_label = fmt_cooldown(PROXY_COOLDOWN_SECONDS)
            if next_idx is not None:
                store.set("active_proxy", next_idx)
                proxy_note = (f"\n🔁 Switched to Proxy {next_idx + 1} (Proxy {used_num} on {cd_label} cooldown)."
                              if used_num is not None else f"\n🔁 Switched to Proxy {next_idx + 1}.")
            elif used_num is not None:
                proxy_note = f"\n⏳ Proxy {used_num} is on {cd_label} cooldown (all proxies currently cooling down)."
            used_proxy_raw = None
        email_marked = False
        if su.get("from_pool"):
            store.mark_email_result(su["email"], completed=bool(result.ok))
            email_marked = True
        if result.ok:
            d = agent.data
            store.add_account({
                "site": domain,
                "email": su["email"],
                "first_name": d.get("first_name", ""),
                "last_name": d.get("last_name", ""),
                "name": d.get("name", ""),
                "dob": d.get("dob", ""),
                "created_at": time.strftime("%Y-%m-%d %H:%M"),
            })
        head = f"✅ <b>Sign Up Completed{esc(run_tag)}</b>" if result.ok else f"❌ <b>Sign Up Not Completed{esc(run_tag)}</b>"
        caption = (f"{head}\n🔗 {esc(domain)}\n📧 {esc(su['email'])}\n💬 {esc(result.message)}"
                   + proxy_note
                   + ("\n📚 Recipe saved. The next sign up on this site will be faster." if result.recipe_saved else "")
                   + ("\n<i>A saved recipe was used.</i>" if result.used_recipe else ""))
        kb = (
            M([[B("🚀 New Sign Up (My Browser)", callback_data="pb:su:new")], [B("🖥️ My Browser", callback_data="pb:menu"), B("◀️ Main Menu", callback_data="menu")]])
            if use_pb
            else M([[B("🚀 New Sign Up", callback_data="su:new")], [B("◀️ Main Menu", callback_data="menu")]])
        )
        if result.screenshot:
            await bot.send_photo(chat_id, result.screenshot, caption=caption[:1000],
                                 parse_mode=ParseMode.HTML, reply_markup=kb)
        else:
            await bot.send_message(chat_id, caption, parse_mode=ParseMode.HTML, reply_markup=kb)
        return "ok" if result.ok else "fail"
    except asyncio.CancelledError:
        c_msg = "⛔ Sign up cancelled. My Browser remains open." if use_pb else "⛔ Sign up cancelled. The browser has been closed."
        c_kb = M([[B("🖥️ My Browser", callback_data="pb:menu"), B("◀️ Main Menu", callback_data="menu")]]) if use_pb else kb_main(chat_id)
        await bot.send_message(chat_id, c_msg, reply_markup=c_kb)
        raise
    except Exception as e:  # noqa: BLE001
        log.exception("job failed")
        await bot.send_message(chat_id, f"❌ Error{esc(run_tag)}: {esc(str(e)[:300])}", parse_mode=ParseMode.HTML,
                               reply_markup=kb_main(chat_id))
        return "fail"
    finally:
        if su.get("from_pool") and not locals().get("email_marked"):
            store.mark_email_result(su["email"], completed=False)
        # Put the used proxy on 6-hour cooldown even if the sign up failed, errored, or was cancelled.
        if used_proxy_raw:
            store.set_proxy_cooldown(used_proxy_raw, PROXY_COOLDOWN_SECONDS)
            next_idx = store.next_available_proxy_index(after_raw=used_proxy_raw)
            if next_idx is not None:
                store.set("active_proxy", next_idx)
        # the live progress log is no longer needed once the result is posted
        await delete_now(bot, chat_id, job.pop("ask_ids", []))
        if job.get("msg"):
            delete_later(job["msg"], AUTO_DELETE or None)


# ---------------------------------------------------------------- button router

# ---------------------------------------------------------------- personal browser (isolated)

def kb_pb_job():
    return M([[B("📺 Live View", callback_data="pb:live"), B("⛔ Stop Task", callback_data="pb:stop")]])


async def show_pb_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, edit: bool = True):
    ps = pb.pb_load()
    eff_key, eff_main, eff_back = pb.effective_ai_config()
    own_key = bool((ps.get("gemini_api_key") or "").strip())
    key_txt = "✅ Own Key" if own_key else ("🔁 Using Main Key" if eff_key else "❌ Not Set")
    main_txt = gemini.short_name(eff_main) if eff_main else "Not set"
    back_txt = gemini.short_name(eff_back) if eff_back else "None"
    act_rec = pb.pb_get_active_recipe()
    act_txt = f"<code>{esc(act_rec['name'])}</code>" if act_rec else "<i>None</i>"
    prof_ok = pb.PB_PROFILE_DIR.exists() and any(pb.PB_PROFILE_DIR.iterdir())
    recs_cnt = len(pb.pb_list_recipes())

    s_main = store.load()
    auto_d = bool(s_main.get("auto_saved_details"))
    vm = verify_method_active()
    vm_label = "🪪 ID Photo" if vm == "id_photo" else "💳 Virtual Card"
    em_unused = store.email_stats().get("unused", 0)
    su_recs_cnt = len(store.list_recipes())

    lines = [
        "🖥️ <b>My Browser (Persistent Personal Browser)</b>",
        "<i>Stays logged into multiple Gmail accounts &amp; runs Sign Ups or custom commands/recipes with Live View.</i>",
        "",
        f"💾 Mode: <b>{'🔌 Real Chrome (' + esc(pb.pb_get('cdp_url')) + ')' if (pb.pb_get('cdp_url') or '').strip() else ('Persistent Profile (Saved)' if prof_ok else 'Persistent Profile (Fresh)')}</b>",
        f"🔑 API Key: <b>{key_txt}</b>",
        f"🤖 Models: <b>{esc(main_txt)}</b>" + (f" | 🛟 {esc(back_txt)}" if eff_back else ""),
        f"⚡ Auto Saved: <b>{'On' if auto_d else 'Off'}</b> | 🛡 Verify: <b>{vm_label}</b> | 📧 Emails: <b>{em_unused} ready</b>",
        f"📚 Signup Recipes: <b>{su_recs_cnt}</b> | Browser Recipes: <b>{recs_cnt}</b> | 🧠 Brain: <b>{len(pb.pb_brain_load())}</b> | ⭐ {act_txt}",
    ]
    rows = [
        [B("🚀 New Sign Up (My Browser)", callback_data="pb:su:new")],
        [B(f"⚡ Auto Saved Details: {'On' if auto_d else 'Off'}", callback_data="pb:auto_details:toggle"),
         B(f"🛡 Verify: {vm_label}", callback_data="verify:menu")],
        [B("📧 Backup Emails", callback_data="email:menu"), B("📬 Auto Gmail OTP", callback_data="gmailotp:menu")],
        [B("📁 Saved Accounts", callback_data="acc:menu"), B("📚 Signup Recipes", callback_data="rec:menu")],
        [B("➕ Add Gmail Account", callback_data="pb:add_gmail"), B("🍪 Import Cookies", callback_data="pb:cookies")],
        [B("💬 Run Command / Recipe", callback_data="pb:run")],
        [B("📺 Live View", callback_data="pb:live"), B("📸 Screenshot", callback_data="pb:shot")],
        [B("📚 Browser Recipes", callback_data="pb:rec:menu"), B("🧠 AI Brain", callback_data="pb:brain")],
        [B("🔑 Browser API Key", callback_data="pb:key:menu"), B("🤖 Browser Models", callback_data="pb:model:menu")],
        [B("🔌 Real Chrome (PC)", callback_data="pb:cdp"), B("🗑 Reset Profile", callback_data="pb:reset_ask")],
        [B("◀️ Main Menu", callback_data="menu")],
    ]
    await reply(update, "\n".join(lines), M(rows), edit=edit)


async def show_pb_key_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, edit: bool = True):
    own_key = (pb.pb_get("gemini_api_key") or "").strip()
    masked = (own_key[:6] + "…" + own_key[-4:]) if len(own_key) > 12 else ("Set" if own_key else "Not set (using Main Bot key)")
    text = (
        "🔑 <b>My Browser — Gemini API Key</b>\n\n"
        f"Current: <code>{esc(masked)}</code>\n\n"
        "<i>You can set a dedicated Gemini API key just for My Browser, or leave it empty to use the main bot key.</i>"
    )
    rows = [[B("✏️ Set Browser API Key", callback_data="pb:key:set")]]
    if own_key:
        rows.append([B("🗑 Clear (Use Main Key)", callback_data="pb:key:del")])
    rows.append([B("◀️ Back to My Browser", callback_data="pb:menu")])
    await reply(update, text, M(rows), edit=edit)


async def show_pb_model_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, edit: bool = True):
    ps = pb.pb_load()
    eff_key, eff_main, eff_back = pb.effective_ai_config()
    text = (
        "🤖 <b>My Browser — Models</b>\n\n"
        f"Main model: <code>{esc(gemini.short_name(eff_main) if eff_main else 'Not set')}</code>"
        + (" <i>(dedicated)</i>" if ps.get("main_model") else " <i>(main bot)</i>" if eff_main else "") + "\n"
        f"Backup model: <code>{esc(gemini.short_name(eff_back) if eff_back else 'None')}</code>"
        + (" <i>(dedicated)</i>" if ps.get("backup_model") else " <i>(main bot)</i>" if eff_back else "")
    )
    rows = [
        [B("📋 List Available Models", callback_data="pb:model:list")],
        [B("⭐ Set Main Model", callback_data="pb:model:set_main"),
         B("🛟 Set Backup Model", callback_data="pb:model:set_backup")],
    ]
    if ps.get("backup_model"):
        rows.append([B("🗑 Clear Backup Model", callback_data="pb:model:clear_backup")])
    rows.append([B("◀️ Back to My Browser", callback_data="pb:menu")])
    await reply(update, text, M(rows), edit=edit)


async def show_pb_model_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    key, _, _ = pb.effective_ai_config()
    if not key:
        await reply(update, "⚠️ Please set a Gemini API key first.", M([[B("🔑 Browser API Key", callback_data="pb:key:menu")]]))
        return
    await reply(update, "⏳ Fetching Gemini models…", kind="temp")
    try:
        models = await gemini.list_models(key)
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ Could not fetch models: {esc(str(e)[:220])}", M([[B("◀️ Back", callback_data="pb:model:menu")]]))
        return
    lines = ["📋 <b>Available Models (tap name to copy):</b>", ""]
    for m in models[:40]:
        ok, desc = gemini.describe_model(m)
        if not ok:
            continue
        sn = gemini.short_name(m.get("name", ""))
        lines.append(f"• <code>{esc(sn)}</code> — {esc(desc)}")
    await reply(update, "\n".join(lines[:45]), M([
        [B("⭐ Set Main Model", callback_data="pb:model:set_main"), B("🛟 Set Backup", callback_data="pb:model:set_backup")],
        [B("◀️ Back", callback_data="pb:model:menu")],
    ]), edit=False)


async def show_pb_recipe_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, edit: bool = True):
    recs = pb.pb_list_recipes()
    act_name = (pb.pb_get("active_recipe") or "").strip().lower()
    lines = [
        "📚 <b>My Browser Recipes</b>",
        "Teach your personal browser custom tasks (Gmail, forms, etc.) in English, Bengali, or Banglish + marked screenshots.",
        "",
        f"⭐ Active Recipe: <code>{esc(act_name)}</code>" if act_name else "⭐ Active Recipe: <i>None</i>",
        "",
    ]
    rows = []
    if recs:
        for i, (name, summary) in enumerate(recs):
            is_act = name.lower() == act_name
            star = "⭐ " if is_act else ""
            lines.append(f"{i + 1}. {star}<b>{esc(name)}</b> ({esc(summary)})")
            rows.append([
                B(f"{'✅ ' if is_act else '⭐ '}{i + 1}. {name[:18]}", callback_data=f"pb:rec:view:{i}"),
                B("👁️", callback_data=f"pb:rec:export:{i}"),
                B("🗑", callback_data=f"pb:rec:del:{i}"),
            ])
    else:
        lines.append("<i>No personal browser recipes yet. Tap ➕ Add Recipe to create one.</i>")
    rows.append([B("➕ Add Recipe", callback_data="pb:rec:add")])
    if act_name:
        rows.append([B("🚫 Clear Active Recipe", callback_data="pb:rec:clear_active")])
    rows.append([B("◀️ Back to My Browser", callback_data="pb:menu")])
    await reply(update, "\n".join(lines), M(rows), edit=edit)


async def show_pb_recipe_detail(update: Update, context: ContextTypes.DEFAULT_TYPE, idx: int, edit: bool = True):
    recs = pb.pb_list_recipes()
    if idx < 0 or idx >= len(recs):
        return await show_pb_recipe_menu(update, context, edit=edit)
    name, summary = recs[idx]
    rec = pb.pb_load_recipe(name) or {}
    is_act = name.lower() == (pb.pb_get("active_recipe") or "").strip().lower()
    lines = [
        f"📚 <b>Recipe: {esc(name)}</b>" + (" ⭐ <i>(Active)</i>" if is_act else ""),
        f"🔗 Site: {esc(rec.get('start_url') or 'Current page')}",
        f"📊 Saved: {esc(summary)}",
    ]
    if rec.get("ai_plan"):
        lines += ["", "<b>🤖 AI Plan:</b>", esc(rec["ai_plan"][:900])]
    elif rec.get("instructions"):
        lines += ["", "<b>📝 Instructions:</b>", esc(rec["instructions"][:900])]
    n_imgs = len(rec.get("guide_images") or [])
    if n_imgs:
        lines.append(f"\n📸 Marked screenshots: <b>{n_imgs}</b>")
    rows = [
        [B("🚀 Run This Recipe Now", callback_data=f"pb:rec:run:{idx}")],
        [B("🚫 Unselect Active" if is_act else "⭐ Set as Active", callback_data=f"pb:rec:activate:{idx}")],
        [B("👁️ View / Copy Full Recipe", callback_data=f"pb:rec:export:{idx}")],
        [B("🗑 Delete Recipe", callback_data=f"pb:rec:del:{idx}")],
        [B("◀️ Back to Recipes", callback_data="pb:rec:menu")],
    ]
    await reply(update, "\n".join(lines), M(rows), edit=edit)


async def analyze_pb_recipe_with_ai(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    draft = ud.get("pb_rec_draft")
    if not draft or not draft.get("name"):
        await show_pb_recipe_menu(update, context, edit=False)
        return
    api_key, model, _ = pb.effective_ai_config()
    name = draft["name"]
    url = draft.get("url", "")
    inst = draft.get("instructions", "")
    photos: list[bytes] = draft.get("photos") or []

    if not api_key or not model:
        pb.pb_save_recipe(name, url, inst, guide_images_bytes=photos)
        pb.pb_set("active_recipe", name)
        ud.pop("pb_rec_draft", None)
        ud["await"] = None
        await reply(update, f"✅ Recipe <b>{esc(name)}</b> saved &amp; set Active.", kind="temp")
        await show_pb_recipe_menu(update, context, edit=False)
        return

    await reply(update, "🤖 Analyzing your personal browser recipe with Gemini…", kind="temp")
    sys_prompt = (
        "You are an expert personal browser automation planner. The user is teaching their persistent Chrome browser "
        "(already logged into their Gmail accounts) how to perform a task. Instructions may be in Bengali, Banglish, "
        "or English, with optional marked screenshots. Convert into clear numbered English steps. "
        'Return ONLY JSON: {"summary": "Step 1: ...\\nStep 2: ...", "questions": ["at most 2 short questions if unclear, else []"]}.'
    )
    parts = [gemini.text_part(f"Recipe name: {name}\nStart URL: {url or '(current page)'}\n\nInstructions:\n{inst}")]
    for i, pb_img in enumerate(photos[:4], 1):
        parts += [gemini.text_part(f"Marked screenshot #{i}:"), gemini.image_part(pb_img)]

    ai_plan = ""
    questions: list[str] = []
    try:
        res = await gemini.generate_json(api_key, model, sys_prompt, parts)
        ai_plan = str(res.get("summary") or "").strip()
        raw_q = res.get("questions") or []
        if isinstance(raw_q, list):
            questions = [str(q).strip() for q in raw_q if str(q).strip()][:2]
    except Exception:  # noqa: BLE001
        ai_plan = ""
        questions = []

    draft["ai_plan"] = ai_plan
    lines = [f"🤖 <b>Recipe Review — {esc(name)}</b>"]
    if ai_plan:
        lines += ["", "<b>Understood Steps:</b>", esc(ai_plan[:1200])]
    if photos:
        lines.append(f"\n📸 Marked screenshots ready: <b>{len(photos)}</b>")
    if questions:
        lines += ["", "<b>❓ Gemini has a question:</b>"]
        for qi, q in enumerate(questions, 1):
            lines.append(f"{qi}. {esc(q)}")
        lines.append("\n<i>Reply with your answer, or tap Save Now.</i>")
    else:
        lines.append("\n✅ Everything looks clear! Tap Save &amp; Set Active below.")
    ud["await"] = "pb_rec_clarify"
    await reply(
        update,
        "\n".join(lines),
        M([
            [B("✅ Save & Set Active", callback_data="pb:rec:save_now")],
            [B("❌ Cancel", callback_data="pb:rec:cancel")],
        ]),
        kind="prompt",
    )


async def launch_pb_job(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    goal: str,
    start_url: str = "",
    recipe: dict | None = None,
):
    app = context.application
    cur = app.bot_data.get("pb_job")
    if cur and cur.get("task") and not cur["task"].done():
        await reply(update, "⏳ A My Browser task is already running. Tap ⛔ Stop Task first.", kb_pb_job(), kind="temp")
        return
    api_key, main_m, _ = pb.effective_ai_config()
    if not api_key or not main_m:
        await reply(
            update,
            "⚠️ Please set a Gemini API key and Main Model in 🖥️ My Browser (or Main Bot) first.",
            M([[B("🔑 Browser API Key", callback_data="pb:key:menu"), B("🤖 Browser Models", callback_data="pb:model:menu")]]),
        )
        return

    chat_id = update.effective_chat.id
    pb_job = {"future": None, "secret": False, "log": [], "msg": None, "chat_id": chat_id, "ask_ids": [], "inbox": []}
    pb_job["task"] = app.create_task(run_pb_job(app, pb_job, goal=goal, start_url=start_url, recipe=recipe))
    app.bot_data["pb_job"] = pb_job


async def run_pb_job(
    app: Application,
    pb_job: dict,
    *,
    goal: str,
    start_url: str = "",
    recipe: dict | None = None,
):
    bot = app.bot
    chat_id = pb_job["chat_id"]
    title = (recipe.get("name") if recipe else None) or goal[:45]
    await clear_screen(bot, chat_id)
    live_note = ""
    try:
        l_url, _ = await pb.ensure_live_view(app.bot_data["pw"], headless=HEADLESS)
        live_note = f"\n📺 Live View: <code>{esc(l_url)}</code>"
    except Exception:  # noqa: BLE001
        pass
    pb_job["live_note"] = live_note
    pb_job["msg"] = await bot.send_message(
        chat_id,
        f"🖥️ <b>My Browser (Live Chat Active)</b> — {esc(title)}{live_note}\n💬 <i>Type anytime to guide or correct me live until you tap Stop Task.</i>\nStarting persistent browser…",
        parse_mode=ParseMode.HTML,
        reply_markup=kb_pb_job(),
    )

    async def progress(text: str):
        pb_job["log"] = (pb_job["log"] + [text])[-8:]
        pb._live_status = text
        body = f"🖥️ <b>My Browser</b> — {esc(title)}{pb_job.get('live_note', '')}\n\n" + "\n".join(esc(x) for x in pb_job["log"])
        try:
            await pb_job["msg"].edit_text(body, parse_mode=ParseMode.HTML, reply_markup=kb_pb_job())
        except BadRequest:
            pass
        except Exception:  # noqa: BLE001
            pass

    async def ask_boss(question: str, secret: bool, shot: bytes | None) -> str:
        fut = asyncio.get_running_loop().create_future()
        pb_job["future"] = fut
        pb_job["secret"] = secret
        note = "\n<i>(Your reply will be deleted immediately after receiving.)</i>" if secret else ""
        caption = f"❓ <b>Boss, input needed:</b>\n{esc(question[:800])}{note}"
        if shot:
            m = await bot.send_photo(chat_id, shot, caption=caption[:1000], parse_mode=ParseMode.HTML, reply_markup=kb_pb_job())
        else:
            m = await bot.send_message(chat_id, caption, parse_mode=ParseMode.HTML, reply_markup=kb_pb_job())
        pb_job.setdefault("ask_ids", []).append(m.message_id)
        try:
            # Never auto-cancel: wait until Boss replies or explicitly taps Stop Task
            kind, val = await fut
            return val
        finally:
            pb_job["future"] = None
            pb_job["secret"] = False

    async def confirm_done(summary: str, shot: bytes | None) -> tuple[str, str]:
        fut = asyncio.get_running_loop().create_future()
        pb_job["future"] = fut
        pb_job["secret"] = False
        caption = (
            f"✅ <b>Boss, looks like the task is complete!</b>\n\n"
            f"💬 {esc(summary[:500])}\n\n"
            "Is everything finished, or should I do anything else?\n"
            "<i>Tap a button below to finish, OR just type your next instruction to continue.</i>"
        )
        kb = M([
            [B("✅ Done & Save Recipe", callback_data="pb:done_save")],
            [B("✅ Done (No Save)", callback_data="pb:done_nosave")],
            [B("⛔ Stop Task", callback_data="pb:stop")],
        ])
        if shot:
            m = await bot.send_photo(chat_id, shot, caption=caption[:1000], parse_mode=ParseMode.HTML, reply_markup=kb)
        else:
            m = await bot.send_message(chat_id, caption, parse_mode=ParseMode.HTML, reply_markup=kb)
        pb_job.setdefault("ask_ids", []).append(m.message_id)
        try:
            kind, val = await fut
            if kind in ("done_save", "done_nosave"):
                return kind, ""
            return "continue", val
        finally:
            pb_job["future"] = None

    try:
        runner = pb.PersonalBrowserJob(
            app.bot_data["pw"],
            ask_boss,
            confirm_done,
            progress,
            goal=goal,
            start_url=start_url,
            recipe=recipe,
            headless=HEADLESS,
            inbox=pb_job["inbox"],
        )
        should_save, summary, recorded = await runner.run()
        saved_note = ""
        if should_save and recorded:
            rname = (recipe.get("name") if recipe else None) or title
            pb.pb_save_recipe(
                rname,
                start_url or (recipe.get("start_url") if recipe else "") or "",
                (recipe.get("instructions") if recipe else "") or goal,
                ai_plan=(recipe.get("ai_plan") if recipe else "") or "",
                recorded_steps=recorded,
            )
            saved_note = f"\n📚 Saved learned steps to recipe <b>{esc(rname)}</b>."
        await bot.send_message(
            chat_id,
            f"✅ <b>My Browser Task Finished</b>\n💬 {esc(summary[:400])}{saved_note}",
            parse_mode=ParseMode.HTML,
            reply_markup=M([[B("🖥️ My Browser", callback_data="pb:menu")], [B("◀️ Main Menu", callback_data="menu")]]),
        )
    except asyncio.CancelledError:
        await bot.send_message(
            chat_id,
            "⛔ My Browser task stopped (your persistent browser login session stays saved).",
            reply_markup=M([[B("🖥️ My Browser", callback_data="pb:menu")], [B("◀️ Main Menu", callback_data="menu")]]),
        )
        raise
    except Exception as e:  # noqa: BLE001
        log.exception("pb_job error")
        await bot.send_message(
            chat_id,
            f"⚠️ My Browser error: {esc(str(e)[:300])}",
            parse_mode=ParseMode.HTML,
            reply_markup=M([[B("🖥️ My Browser", callback_data="pb:menu")], [B("◀️ Main Menu", callback_data="menu")]]),
        )
    finally:
        await delete_now(bot, chat_id, pb_job.pop("ask_ids", []))
        if pb_job.get("msg"):
            delete_later(pb_job["msg"], AUTO_DELETE or None)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    q = update.callback_query
    data = q.data or ""
    await q.answer()
    ud = context.user_data

    # Guard admin-only sections from approved non-admin users
    if (
        data.startswith(("admin:", "sys:", "key:", "model:", "proxy:", "guide:", "pb:"))
        or data in ("menu:account", "menu:system", "status", "help")
    ) and not is_admin(update):
        await reply(update, "⛔ Admin access only.", kind="temp")
        return

    if data == "menu":
        ud["await"] = None
        await reply(update, await render_main_text(context.application, _uid_of(update)), kb_main(_uid_of(update)), edit=True)
    elif data == "menu:account":
        ud["await"] = None
        await reply(update, "🧰 <b>Account &amp; Data</b>\nChoose a section below.", kb_account_menu(), edit=True)
    elif data == "menu:system":
        ud["await"] = None
        await reply(update, "⚙️ <b>AI &amp; System</b>\nChoose a section below.", kb_system_menu(), edit=True)
    elif data == "sys:pc_browser:cycle":
        order = ("chrome", "brave", "edge")
        cur = br.normalize_pc_browser(store.get("pc_browser"))
        nxt = order[(order.index(cur) + 1) % len(order)]
        store.set("pc_browser", nxt)
        await reply(update, "⚙️ <b>AI &amp; System</b>\nChoose a section below.", kb_system_menu(), edit=True)
    elif data == "sys:pc_profile:toggle":
        store.set("pc_fresh_chrome_profile", not store.get("pc_fresh_chrome_profile"))
        await reply(update, "⚙️ <b>AI &amp; System</b>\nChoose a section below.", kb_system_menu(), edit=True)
    elif data == "admin:menu":
        ud["await"] = None
        await show_admin_menu(update, context, edit=True)
    elif data.startswith("admin:approve:"):
        target_uid = int(data.rsplit(":", 1)[-1])
        entry = store.approve_user(target_uid)
        try:
            await context.bot.send_message(
                target_uid,
                "✅ <b>Access Approved!</b>\n\nYour request has been approved by the owner. Send /menu to get started.",
                parse_mode=ParseMode.HTML,
                reply_markup=kb_main(target_uid),
            )
        except Exception:  # noqa: BLE001
            pass
        await show_admin_menu(update, context, edit=True)
    elif data.startswith("admin:decline:"):
        target_uid = int(data.rsplit(":", 1)[-1])
        store.decline_user(target_uid)
        try:
            await context.bot.send_message(
                target_uid,
                "❌ <b>Access Request Declined</b>\n\nYour request was declined by the administrator.",
                parse_mode=ParseMode.HTML,
            )
        except Exception:  # noqa: BLE001
            pass
        await show_admin_menu(update, context, edit=True)
    elif data.startswith("admin:block:"):
        target_uid = int(data.rsplit(":", 1)[-1])
        store.block_user(target_uid)
        try:
            await context.bot.send_message(
                target_uid,
                "🚫 <b>Access Restricted</b>\n\nYour access to this bot has been revoked by the administrator.",
                parse_mode=ParseMode.HTML,
            )
        except Exception:  # noqa: BLE001
            pass
        await show_admin_menu(update, context, edit=True)
    elif data.startswith("admin:unblock:"):
        target_uid = int(data.rsplit(":", 1)[-1])
        store.unblock_user(target_uid)
        try:
            await context.bot.send_message(
                target_uid,
                "🔓 <b>Access Restored!</b>\n\nYour access has been restored by the administrator. Send /menu to continue.",
                parse_mode=ParseMode.HTML,
                reply_markup=kb_main(target_uid),
            )
        except Exception:  # noqa: BLE001
            pass
        await show_admin_menu(update, context, edit=True)
    elif data.startswith("admin:delblock:"):
        target_uid = int(data.rsplit(":", 1)[-1])
        store.remove_blocked_user(target_uid)
        await show_admin_menu(update, context, edit=True)

    elif data == "pb:menu":
        ud["await"] = None
        await show_pb_menu(update, context, edit=True)
    elif data == "pb:add_gmail":
        ud["await"] = None
        await launch_pb_job(
            update, context,
            goal=(
                "Log in to a new Gmail account inside this persistent browser via Google's AddSession page. "
                "Ask Boss for the Gmail address, then password (secret=true), then any 2-Step Verification code "
                "or phone confirmation prompt until the Gmail inbox/account is logged in."
            ),
            start_url="https://accounts.google.com/AddSession?continue=https://mail.google.com/mail/",
        )
    elif data == "pb:run":
        act = pb.pb_get_active_recipe()
        ud["await"] = "pb_cmd"
        rows = []
        extra = ""
        if act:
            rows.append([B(f"🚀 Run Active: {act['name'][:22]}", callback_data="pb:run_active")])
            extra = f"\n⭐ Active Recipe: <b>{esc(act['name'])}</b>"
        rows.append([B("◀️ Back to My Browser", callback_data="pb:menu")])
        await reply(
            update,
            "💬 <b>Run Command in My Browser</b>" + extra + "\n\n"
            "Type any instruction (English, Bengali, or Banglish) — or include a website URL.\n"
            "<i>Example: Open Gmail and check the latest verification code.</i>",
            M(rows),
            kind="prompt",
        )
    elif data == "pb:run_active":
        act = pb.pb_get_active_recipe()
        ud["await"] = None
        if not act:
            await show_pb_menu(update, context, edit=True)
        else:
            await launch_pb_job(
                update, context,
                goal=act.get("ai_plan") or act.get("instructions") or f"Execute recipe {act['name']}",
                start_url=act.get("start_url") or "",
                recipe=act,
            )
    elif data == "pb:live":
        try:
            l_url, lan_url = await pb.ensure_live_view(context.application.bot_data["pw"], headless=HEADLESS)
            lines = [
                "📺 <b>My Browser — Live View</b>",
                "",
                f"📱 Same device (Phone/PC): <code>{esc(l_url)}</code>",
            ]
            if lan_url:
                lines.append(f"📶 Same Wi-Fi (Phone ↔ PC): <code>{esc(lan_url)}</code>")
            lines += [
                "",
                "<i>Open the link in Chrome/Via browser to watch live AND tap/click or type directly on the screen.</i>",
            ]
            await update.effective_chat.send_message(
                "\n".join(lines),
                parse_mode=ParseMode.HTML,
                reply_markup=M([[B("🖥️ My Browser", callback_data="pb:menu")]]),
            )
        except Exception as e:  # noqa: BLE001
            await reply(update, f"⚠️ Live View error: {esc(str(e)[:200])}", kind="temp")
    elif data == "pb:shot":
        await reply(update, "📸 Capturing My Browser screenshot…", kind="temp")
        shot, cur_url = await pb.take_screenshot(context.application.bot_data["pw"], headless=HEADLESS)
        if shot:
            await update.effective_chat.send_photo(
                shot,
                caption=f"🖥️ <b>My Browser</b>\n🔗 {esc(cur_url[:200])}",
                parse_mode=ParseMode.HTML,
                reply_markup=M([[B("🖥️ My Browser", callback_data="pb:menu")]]),
            )
        else:
            await reply(update, "⚠️ Could not capture screenshot.", M([[B("🖥️ My Browser", callback_data="pb:menu")]]))
    elif data == "pb:done_save":
        pj = context.application.bot_data.get("pb_job")
        if pj and pj.get("future") and not pj["future"].done():
            pj["future"].set_result(("done_save", ""))
    elif data == "pb:done_nosave":
        pj = context.application.bot_data.get("pb_job")
        if pj and pj.get("future") and not pj["future"].done():
            pj["future"].set_result(("done_nosave", ""))
    elif data == "pb:stop":
        pj = context.application.bot_data.get("pb_job")
        if pj and pj.get("task") and not pj["task"].done():
            pj["task"].cancel()
        else:
            await show_pb_menu(update, context, edit=True)
    elif data == "pb:key:menu":
        await show_pb_key_menu(update, context, edit=True)
    elif data == "pb:key:set":
        ud["await"] = "pb_key"
        await reply(update, "🔑 Paste and send the dedicated Gemini API key for <b>My Browser</b>.\n<i>Your message will be deleted immediately.</i>",
                    M([[B("◀️ Cancel", callback_data="pb:key:menu")]]), kind="prompt")
    elif data == "pb:key:del":
        pb.pb_set("gemini_api_key", "")
        await show_pb_key_menu(update, context, edit=True)
    elif data == "pb:model:menu":
        await show_pb_model_menu(update, context, edit=True)
    elif data == "pb:model:list":
        await show_pb_model_list(update, context)
    elif data in ("pb:model:set_main", "pb:model:set_backup"):
        slot = "main" if data.endswith("main") else "backup"
        ud["await"] = f"pb_model_{slot}"
        await reply(update, f"✏️ Send the Gemini model name for My Browser <b>{slot}</b> model (e.g. <code>gemini-2.5-flash</code>).",
                    M([[B("◀️ Cancel", callback_data="pb:model:menu")]]), kind="prompt")
    elif data == "pb:model:clear_backup":
        pb.pb_set("backup_model", "")
        await show_pb_model_menu(update, context, edit=True)
    elif data == "pb:rec:menu":
        ud.pop("pb_rec_draft", None)
        ud["await"] = None
        await show_pb_recipe_menu(update, context, edit=True)
    elif data == "pb:rec:add":
        ud["pb_rec_draft"] = {"name": "", "url": "", "instructions": "", "ai_plan": "", "photos": []}
        ud["await"] = "pb_rec_name"
        await reply(
            update,
            "➕ <b>Add My Browser Recipe</b>\n\n✏️ First, send a short name for this recipe (e.g. <code>Gmail Check</code> or <code>Facebook Post</code>).",
            M([[B("❌ Cancel", callback_data="pb:rec:cancel")]]),
            kind="prompt",
        )
    elif data == "pb:rec:clear_active":
        pb.pb_set("active_recipe", "")
        await show_pb_recipe_menu(update, context, edit=True)
    elif data == "pb:rec:analyze":
        ud["await"] = None
        await analyze_pb_recipe_with_ai(update, context)
    elif data == "pb:rec:save_now":
        draft = ud.pop("pb_rec_draft", None)
        ud["await"] = None
        if draft and draft.get("name"):
            pb.pb_save_recipe(
                draft["name"],
                draft.get("url", ""),
                draft.get("instructions", ""),
                ai_plan=draft.get("ai_plan", ""),
                guide_images_bytes=draft.get("photos") or [],
            )
            pb.pb_set("active_recipe", draft["name"])
            await reply(update, f"✅ Recipe <b>{esc(draft['name'])}</b> saved &amp; set Active!", kind="temp")
        await show_pb_recipe_menu(update, context, edit=False)
    elif data == "pb:rec:cancel":
        ud.pop("pb_rec_draft", None)
        ud["await"] = None
        await show_pb_recipe_menu(update, context, edit=True)
    elif data.startswith("pb:rec:view:"):
        await show_pb_recipe_detail(update, context, int(data.split(":")[3]), edit=True)
    elif data.startswith("pb:rec:run:"):
        recs = pb.pb_list_recipes()
        i = int(data.split(":")[3])
        if 0 <= i < len(recs):
            rec = pb.pb_load_recipe(recs[i][0])
            if rec:
                await launch_pb_job(
                    update, context,
                    goal=rec.get("ai_plan") or rec.get("instructions") or f"Execute recipe {rec['name']}",
                    start_url=rec.get("start_url") or "",
                    recipe=rec,
                )
    elif data.startswith("pb:rec:activate:"):
        recs = pb.pb_list_recipes()
        i = int(data.split(":")[3])
        if 0 <= i < len(recs):
            nm = recs[i][0]
            if (pb.pb_get("active_recipe") or "").strip().lower() == nm.lower():
                pb.pb_set("active_recipe", "")
            else:
                pb.pb_set("active_recipe", nm)
        await show_pb_recipe_menu(update, context, edit=True)
    elif data.startswith("pb:rec:export:"):
        recs = pb.pb_list_recipes()
        i = int(data.split(":")[3])
        if 0 <= i < len(recs):
            nm = recs[i][0]
            txt = pb.pb_format_recipe_export(nm)
            if txt and len(txt) <= 3600:
                await update.effective_chat.send_message(
                    f"👁️ <b>My Browser Recipe — {esc(nm)}</b>\n\n<pre>{esc(txt)}</pre>",
                    parse_mode=ParseMode.HTML,
                )
            elif txt:
                bio = io.BytesIO(txt.encode("utf-8"))
                bio.name = f"pb_recipe_{nm}.txt"
                await update.effective_chat.send_document(document=bio, caption=f"👁️ Full recipe: {nm}")
    elif data.startswith("pb:rec:del:"):
        recs = pb.pb_list_recipes()
        i = int(data.split(":")[3])
        if 0 <= i < len(recs):
            pb.pb_delete_recipe(recs[i][0])
        await show_pb_recipe_menu(update, context, edit=True)
    elif data == "pb:brain":
        lessons = pb.pb_brain_load()
        lines = [
            "🧠 <b>My Browser — Self-Learning AI Brain</b>",
            "<i>Automatically learns from your live corrections &amp; recipes and applies them in future runs.</i>",
            "",
        ]
        if lessons:
            for i, it in enumerate(lessons[-15:], 1):
                st = f"[{esc(it['site'])}] " if it.get("site") else ""
                lines.append(f"{i}. {st}{esc(it.get('rule', ''))}")
        else:
            lines.append("<i>No lessons learned yet. Guide the bot live or teach a rule below!</i>")
        await reply(
            update,
            "\n".join(lines),
            M([
                [B("➕ Teach Brain a Rule", callback_data="pb:brain_add")],
                [B("🗑 Clear Brain", callback_data="pb:brain_clear"), B("◀️ Back", callback_data="pb:menu")],
            ]),
            edit=True,
        )
    elif data == "pb:brain_add":
        ud["await"] = "pb_brain_add"
        await reply(
            update,
            "🧠 Send a permanent rule/tip you want My Browser to remember (Bengali or English).\n"
            "<i>Example: Google Family Link-এ birth year ফিল্ড আগে ক্লিয়ার করে শুধু 2014 বসাবে।</i>",
            M([[B("❌ Cancel", callback_data="pb:brain")]]),
            kind="prompt",
        )
    elif data == "pb:brain_clear":
        pb.pb_brain_clear()
        await reply(update, "✅ AI Brain memory cleared.", kind="temp")
        await show_pb_menu(update, context, edit=False)
    elif data == "pb:cdp":
        cur_cdp = (pb.pb_get("cdp_url") or "").strip()
        ud["await"] = "pb_cdp"
        await reply(
            update,
            "🔌 <b>Connect Real Chrome Profile (PC / Zero Captcha)</b>\n\n"
            f"Current: <code>{esc(cur_cdp) if cur_cdp else 'Off (using built-in persistent profile)'}</code>\n\n"
            "<b>How to use on Windows PC:</b>\n"
            "1. Open Command Prompt / Win+R and run:\n"
            "<code>chrome.exe --remote-debugging-port=9222 --user-data-dir=\"C:\\MyBotChrome\"</code>\n"
            "2. Log into your Gmail accounts normally in that Chrome window.\n"
            "3. Send <code>http://127.0.0.1:9222</code> here to connect!\n\n"
            "<i>Send <code>off</code> to disconnect and go back to built-in profile.</i>",
            M([
                [B("🔌 Connect Default (127.0.0.1:9222)", callback_data="pb:cdp_default")],
                [B("❌ Disconnect (Use Built-in)", callback_data="pb:cdp_off")],
                [B("◀️ Back", callback_data="pb:menu")],
            ]),
            edit=True,
        )
    elif data == "pb:cdp_default":
        ud.pop("await", None)
        await pb.close_browser()
        pb.pb_set("cdp_url", "http://127.0.0.1:9222")
        await reply(update, "✅ Real Chrome CDP set to <code>http://127.0.0.1:9222</code>.", kind="temp")
        await show_pb_menu(update, context, edit=False)
    elif data == "pb:cdp_off":
        ud.pop("await", None)
        await pb.close_browser()
        pb.pb_set("cdp_url", "")
        await reply(update, "✅ Switched back to built-in persistent profile.", kind="temp")
        await show_pb_menu(update, context, edit=False)
    elif data == "pb:cookies":
        ud["await"] = "pb_cookies"
        await reply(
            update,
            "🍪 <b>Import Browser Cookies (JSON)</b>\n\n"
            "If Google blocks automated sign-in on this device, export your Gmail/Google cookies as <b>JSON</b> "
            "(using <i>Cookie-Editor</i> extension in Chrome/Kiwi/Mises) and either:\n"
            "• <b>Paste the JSON</b> here, OR\n"
            "• <b>Upload the .json file</b> directly.\n\n"
            "<i>Your message/file will be deleted immediately after import, and the login stays saved permanently in My Browser.</i>",
            M([[B("❌ Cancel", callback_data="pb:menu")]]),
            kind="prompt",
        )
    elif data == "pb:reset_ask":
        await reply(
            update,
            "🗑 <b>Reset My Browser Profile?</b>\n\n"
            "This will log out all Gmail accounts and clear cookies/cache from <code>data/personal_browser/profile</code>.\n"
            "<i>(Your saved recipes, API key, and main signup bot are NOT touched.)</i>",
            M([
                [B("🗑 Yes, Reset Browser Profile", callback_data="pb:reset_go")],
                [B("◀️ Cancel", callback_data="pb:menu")],
            ]),
            edit=True,
        )
    elif data == "pb:reset_go":
        await pb.reset_profile()
        await reply(update, "✅ My Browser profile cleared.", kind="temp")
        await show_pb_menu(update, context, edit=False)
    elif data == "auto_details:toggle":
        store.set("auto_saved_details", not store.get("auto_saved_details"))
        await reply(update, await render_main_text(context.application, _uid_of(update)), kb_main(_uid_of(update)), edit=True)
    elif data == "su:change_url":
        if "su" not in ud:
            ud["su"] = {"url": None, "email": None, "notes": [], "data": {}, "hint": None}
        ud["await"] = "su_url"
        await reply(update, "🔗 Send the new site link to sign up on.", kind="prompt")
    elif data == "status":
        await reply(update, status_text(), kb_back(), edit=True)
    elif data == "help":
        await reply(update, HELP, kb_back(), edit=True)
    elif data == "sys:restart":
        await reply(
            update,
            "🔄 <b>Restart Bot</b>\n\n"
            "This will stop any running sign up, close any open browser, and restart the bot fresh.\n"
            "Your saved Gemini API key, cards, ID photos, emails, proxies, and recipes will be kept.",
            M([
                [B("✅ Yes, Restart Now", callback_data="sys:restart_go")],
                [B("◀️ Cancel", callback_data="menu")],
            ]),
            edit=True,
        )
    elif data == "sys:restart_go":
        await reply(update, "🔄 <b>Restarting bot…</b>\nI'll be back online in a few seconds.", edit=True)
        asyncio.create_task(_restart_process(context.application, factory_reset=False))
    elif data == "sys:reset":
        await reply(
            update,
            "🧨 <b>Factory Reset (Wipe Everything)</b>\n\n"
            "This will permanently delete <b>EVERYTHING</b>:\n"
            "• Gemini API key &amp; models\n"
            "• Saved cards &amp; ID photos\n"
            "• Backup emails &amp; Gmail OTP\n"
            "• Proxies, site guides, recipes, screenshots &amp; saved accounts\n\n"
            "The bot will then restart completely fresh like a new device.\n"
            "<i>(Your .env bot token stays intact so Telegram stays connected.)</i>",
            M([
                [B("🧨 Yes, Wipe Everything & Restart", callback_data="sys:reset_go")],
                [B("◀️ Cancel", callback_data="menu")],
            ]),
            edit=True,
        )
    elif data == "sys:reset_go":
        await reply(
            update,
            "🧨 <b>Factory Reset complete!</b>\nAll saved data wiped. Restarting a brand-new bot…",
            edit=True,
        )
        asyncio.create_task(_restart_process(context.application, factory_reset=True))

    elif data == "key:menu":
        await show_key_menu(update, context)
    elif data == "key:set":
        ud["await"] = "key"
        await reply(update, "✏️ Paste and send your Gemini API key.\n"
                            "<i>The message will be deleted after it is saved.</i>", kind="prompt")
    elif data == "key:del":
        store.set("gemini_api_key", "")
        context.application.bot_data.pop("models_cache", None)
        await show_key_menu(update, context)

    elif data == "model:menu":
        await show_model_menu(update, context)
    elif data == "model:list":
        await show_model_list(update, context)
    elif data in ("model:set_main", "model:set_backup"):
        slot = "main" if data.endswith("main") else "backup"
        ud["await"] = f"model_{slot}"
        label = "main" if slot == "main" else "backup"
        await reply(update, f"✏️ Paste and send the {label} model name (as copied from the model list).",
                    kind="prompt")
    elif data == "model:test":
        await test_models(update, context)
    elif data == "model:clear_backup":
        store.set("backup_model", "")
        await show_model_menu(update, context)

    elif data == "verify:menu":
        ud["await"] = None
        await show_verify_menu(update, context, edit=True)
    elif data.startswith("verify:set:"):
        chosen = data.split(":")[2]
        if chosen in ("id_photo", "card"):
            store.set("verify_method", chosen)
        await show_verify_menu(update, context, edit=True)

    elif data == "card:menu":
        ud["await"] = None
        await show_cards_menu(update, context, edit=True)
    elif data == "card:add":
        ud["await"] = "card_add"
        await reply(update, CARDS_ADD_PROMPT, M([[B("◀️ Back to Cards", callback_data="card:menu")]]), kind="prompt")
    elif data.startswith("card:use:"):
        idx = int(data.split(":")[2])
        cards = store.list_cards()
        if 0 <= idx < len(cards):
            store.set("last_card", cards[idx])
        await show_cards_menu(update, context, edit=True)
    elif data.startswith("card:clearcd:"):
        idx = int(data.split(":")[2])
        cards = store.list_cards()
        if 0 <= idx < len(cards):
            store.clear_card_cooldown(cards[idx])
        await show_cards_menu(update, context, edit=True)
    elif data == "card:clearall":
        store.clear_all_card_cooldowns()
        await show_cards_menu(update, context, edit=True)
    elif data.startswith("card:del:"):
        idx = int(data.split(":")[2])
        store.remove_card(idx)
        await show_cards_menu(update, context, edit=True)

    elif data == "idphoto:menu":
        ud["await"] = None
        await show_idphoto_menu(update, context, edit=True)
    elif data == "idphoto:add":
        ud["await"] = "idphoto_add"
        await reply(
            update,
            IDPHOTO_ADD_PROMPT,
            M([[B("✅ Done / Back to ID Photos", callback_data="idphoto:menu")]]),
            kind="prompt",
        )
    elif data.startswith("idphoto:use:"):
        idx = int(data.split(":")[2])
        photos = store.list_id_photos()
        if 0 <= idx < len(photos):
            store.set("active_id_photo", photos[idx]["id"])
        await show_idphoto_menu(update, context, edit=True)
    elif data.startswith("idphoto:view:"):
        idx = int(data.split(":")[2])
        photos = store.list_id_photos()
        if 0 <= idx < len(photos):
            fp = store.id_photo_path(photos[idx])
            if fp:
                with open(fp, "rb") as fh:
                    m = await update.get_bot().send_photo(
                        update.effective_chat.id, fh, caption=f"🪪 Saved ID Photo #{idx + 1}"
                    )
                delete_later(m, INFO_DELETE)
    elif data.startswith("idphoto:clearcd:"):
        idx = int(data.split(":")[2])
        photos = store.list_id_photos()
        if 0 <= idx < len(photos):
            store.clear_id_photo_cooldown(photos[idx])
        await show_idphoto_menu(update, context, edit=True)
    elif data == "idphoto:clearall":
        store.clear_all_id_photo_cooldowns()
        await show_idphoto_menu(update, context, edit=True)
    elif data.startswith("idphoto:del:"):
        idx = int(data.split(":")[2])
        store.remove_id_photo(idx)
        await show_idphoto_menu(update, context, edit=True)

    elif data == "proxy:menu":
        await show_proxy_menu(update, context, edit=True)
    elif data == "proxy:add":
        ud["await"] = "proxy"
        await reply(update, "➕ Send one or more proxies, one per line.\n\n"
                            "Supported formats:\n<code>http://user:pass@1.2.3.4:8080</code>\n"
                            "<code>1.2.3.4:8080:user:pass</code>\n<code>1.2.3.4:8080</code>\n"
                            "<code>socks5://1.2.3.4:1080</code> (without authentication)", kind="prompt")
    elif data == "proxy:testall":
        await test_all_proxies(update, context)
    elif data == "proxy:auto":
        store.set("auto_switch", not store.get("auto_switch"))
        await show_proxy_menu(update, context, edit=True)
    elif data == "proxy:req":
        store.set("require_proxy", not store.get("require_proxy"))
        await show_proxy_menu(update, context, edit=True)
    elif data == "proxy:deldead":
        n = store.remove_proxies(store.get("dead_proxies") or [])
        try:
            await q.edit_message_text(f"🗑 Deleted {n} proxy(s).")
            delete_later(q.message)
        except BadRequest:
            pass
    elif data == "gmailotp:menu":
        ud["await"] = None
        await show_gmail_otp_menu(update, context, edit=True)
    elif data == "gmailotp:set":
        ud["await"] = "gmailotp_set"
        await reply(
            update,
            GMAIL_OTP_SET_PROMPT,
            M([[B("◀️ Back", callback_data="gmailotp:menu")]]),
            kind="prompt",
        )
    elif data == "gmailotp:toggle":
        store.set("gmail_auto_otp", not store.get("gmail_auto_otp"))
        await show_gmail_otp_menu(update, context, edit=True)
    elif data == "gmailotp:test":
        s_otp = store.load()
        await reply(update, "🧪 Testing Gmail IMAP connection…", kind="temp")
        ok, msg = await imap_otp.test_connection(s_otp.get("gmail_address", ""), s_otp.get("gmail_app_password", ""))
        await reply(update, ("✅ " if ok else "❌ ") + esc(msg), kind="info")
    elif data == "gmailotp:del":
        store.set("gmail_address", "")
        store.set("gmail_app_password", "")
        await reply(update, "🗑 Gmail Auto OTP removed.", kind="temp")
        await show_gmail_otp_menu(update, context, edit=True)
    elif data == "email:menu":
        ud["await"] = None
        await show_emails_menu(update, context, edit=True)
    elif data == "email:toggle":
        store.set("use_backup_emails", not store.get("use_backup_emails"))
        await show_emails_menu(update, context, edit=True)
    elif data == "email:add":
        ud["await"] = "email_add"
        await reply(
            update,
            EMAIL_ADD_PROMPT,
            M([[B("◀️ Back to Backup Emails", callback_data="email:menu")]]),
            kind="prompt",
        )
    elif data == "email:rem":
        ud["await"] = "email_rem"
        await reply(
            update,
            EMAIL_REM_PROMPT,
            M([[B("◀️ Back to Backup Emails", callback_data="email:menu")]]),
            kind="prompt",
        )
    elif data == "email:download":
        await send_emails_file(update, context)
    elif data == "acc:menu":
        await show_accounts_menu(update, context)
    elif data == "acc:file":
        await send_accounts_file(update, context)
    elif data == "acc:del_ask":
        items = store.list_accounts()
        if not items:
            await show_accounts_menu(update, context)
        else:
            await reply(
                update,
                f"🗑 <b>Delete Saved Accounts?</b>\n\nThis will permanently delete all <b>{len(items)}</b> saved accounts.",
                M([
                    [B("🗑 Yes, Delete All", callback_data="acc:del_go")],
                    [B("◀️ Cancel", callback_data="acc:menu")],
                ]),
                edit=True,
            )
    elif data == "acc:del_go":
        removed_n = store.clear_accounts()
        await reply(update, f"🗑 Deleted <b>{removed_n}</b> saved account(s).", kind="temp")
        await show_accounts_menu(update, context, edit=False)
    elif data == "proxy:off":
        store.set("active_proxy", None)
        await show_proxy_menu(update, context, edit=True)
    elif data == "proxy:ip":
        raw = store.active_proxy_string()
        idx = store.get("active_proxy") if raw else None
        await proxy_test(update, context, idx)
    elif data == "proxy:noop":
        return
    elif data.startswith("proxy:page:"):
        page = int(data.split(":")[2])
        await show_proxy_menu(update, context, edit=True, page=page)
    elif data.startswith("proxy:"):
        _, op, n = data.split(":")
        i = int(n)
        s = store.load()
        if i >= len(s["proxies"]):
            await show_proxy_menu(update, context, edit=True)
            return
        if op == "use":
            raw_sel = s["proxies"][i]
            cooldowns = s.get("proxy_cooldowns") or {}
            cooldowns.pop(raw_sel, None)
            s["proxy_cooldowns"] = cooldowns
            s["active_proxy"] = i
            store.save(s)
            await show_proxy_menu(update, context, edit=True)
        elif op == "test":
            await proxy_test(update, context, i)
        elif op == "del":
            store.remove_proxies([s["proxies"][i]])
            await show_proxy_menu(update, context, edit=True)

    elif data == "rec:menu":
        ud.pop("rec_draft", None)
        ud["await"] = None
        await show_recipe_menu(update, context)
    elif data == "rec:add":
        ud["rec_draft"] = {"url": "", "instructions": "", "ai_plan": "", "photos": []}
        ud["await"] = "rec_url"
        await reply(
            update,
            "➕ <b>Add New Recipe</b>\n\n🔗 Send the website link for this recipe (e.g. <code>https://example.com/signup</code>).",
            M([[B("❌ Cancel", callback_data="rec:cancel")]]),
            kind="prompt",
        )
    elif data == "rec:clear_active":
        store.set("active_recipe", "")
        store.set("last_url", "")
        await show_recipe_menu(update, context)
    elif data == "rec:analyze":
        ud["await"] = None
        await analyze_recipe_with_ai(update, context)
    elif data == "rec:save_now":
        draft = ud.pop("rec_draft", None)
        ud["await"] = None
        if draft and draft.get("url"):
            dom = domain_of(draft["url"])
            store.save_custom_recipe(
                dom,
                draft["url"],
                draft.get("instructions", ""),
                ai_plan=draft.get("ai_plan", ""),
                guide_images_bytes=draft.get("photos") or [],
                required_fields=draft.get("required_fields"),
            )
            store.set("active_recipe", dom)
            store.set("last_url", draft["url"])
            await reply(update, f"✅ Recipe saved &amp; set as Active for <code>{esc(dom)}</code>!", kind="temp")
        await show_recipe_menu(update, context, edit=False)
    elif data == "rec:cancel":
        ud.pop("rec_draft", None)
        ud["await"] = None
        await show_recipe_menu(update, context)
    elif data.startswith("rec:view:"):
        i = int(data.split(":")[2])
        await show_recipe_detail(update, context, i)
    elif data.startswith("rec:export:"):
        recs = store.list_recipes()
        i = int(data.split(":")[2])
        if 0 <= i < len(recs):
            dom = recs[i][0]
            txt = store.format_recipe_export(dom)
            if not txt:
                await reply(update, "No recipe details saved yet.", kind="temp")
            elif len(txt) <= 3600:
                await update.effective_chat.send_message(
                    f"👁️ <b>Updated Recipe — {esc(dom)}</b>\n"
                    f"<i>Tap to copy and paste into any account's ➕ Add Recipe:</i>\n\n"
                    f"<pre>{esc(txt)}</pre>",
                    parse_mode=ParseMode.HTML,
                )
            else:
                bio = io.BytesIO(txt.encode("utf-8"))
                bio.name = f"recipe_{dom}.txt"
                await update.effective_chat.send_document(
                    document=bio,
                    caption=f"👁️ Full updated recipe for {dom} (copy-paste into ➕ Add Recipe).",
                )
    elif data.startswith("rec:activate:"):
        recs = store.list_recipes()
        i = int(data.split(":")[2])
        if 0 <= i < len(recs):
            dom = recs[i][0]
            cur = (store.get("active_recipe") or "").strip().lower()
            if cur == dom.lower():
                store.set("active_recipe", "")
                store.set("last_url", "")
            else:
                store.set("active_recipe", dom)
                rec = store.load_recipe(dom) or {}
                if rec.get("start_url"):
                    store.set("last_url", rec["start_url"])
        await show_recipe_menu(update, context)
    elif data == "rec:toggle":
        store.set("use_recipes", not store.get("use_recipes"))
        await show_recipe_menu(update, context)
    elif data.startswith("rec:del:"):
        recs = store.list_recipes()
        i = int(data.split(":")[2])
        if i < len(recs):
            store.delete_recipe(recs[i][0])
        await show_recipe_menu(update, context)

    elif data == "guide:menu":
        await show_guide_menu(update, context)
    elif data == "guide:add":
        ud["await"] = "guide"
        await reply(update, "✏️ Send the site on the first line and the steps below it:\n\n" + GUIDE_EXAMPLE,
                    kind="prompt")
    elif data.startswith("guide:"):
        _, op, n = data.split(":")
        guides = store.get("site_guides") or {}
        keys = sorted(guides, key=str.lower)
        i = int(n)
        if i < len(keys):
            if op == "view":
                await reply(update, f"📝 <b>{esc(keys[i])}</b>\n\n{esc(guides[keys[i]])}",
                            M([[B("◀️ Site Guides", callback_data="guide:menu")]]))
                return
            if op == "del":
                guides.pop(keys[i])
                store.set("site_guides", guides)
        await show_guide_menu(update, context)

    elif data == "su:new":
        await start_signup_flow(update, context, use_pb=False)
    elif data == "pb:su:new":
        await start_signup_flow(update, context, use_pb=True)
    elif data == "pb:auto_details:toggle":
        store.set("auto_saved_details", not store.get("auto_saved_details"))
        await show_pb_menu(update, context, edit=True)
    elif data.startswith("su:loop:"):
        cnt = int(data.rsplit(":", 1)[-1])
        pending_url = ud.pop("su_pending_url", None)
        pending_pb = bool(ud.pop("su_pending_use_pb", False))
        ud["await"] = None
        await start_signup_flow(update, context, url=pending_url, loop_count=cnt, use_pb=pending_pb)
    elif data == "su:loop_enable_emails":
        store.set("use_backup_emails", True)
        pending_url = ud.pop("su_pending_url", None)
        pending_pb = bool(ud.pop("su_pending_use_pb", False))
        cnt = int(ud.pop("su_pending_loop", 1) or 1)
        ud["await"] = None
        await start_signup_flow(update, context, url=pending_url, loop_count=cnt, use_pb=pending_pb)
    elif data in ("su:profile_last", "su:profile_skip"):
        if "su" not in ud:
            await reply(update, "This sign up has expired. Please start again.", kb_main(_uid_of(update)))
            return
        if data == "su:profile_last":
            ud["su"]["data"].update(store.get("last_profile") or {})
        if verify_method_active() == "card":
            await ask_card(update, context)
        else:
            await ask_idphoto(update, context)
    elif data in ("su:card_last", "su:card_skip"):
        if "su" not in ud:
            await reply(update, "This sign up has expired. Please start again.", kb_main(_uid_of(update)))
            return
        if data == "su:card_last":
            ud["su"]["data"].update(store.get_available_card() or store.get("last_card") or {})
            pf.derive(ud["su"]["data"])
        await ask_referral(update, context)
    elif data in ("su:idphoto_last", "su:idphoto_skip"):
        if "su" not in ud:
            await reply(update, "This sign up has expired. Please start again.", kb_main(_uid_of(update)))
            return
        if data == "su:idphoto_last":
            avail = store.get_available_id_photo()
            if avail:
                fp = store.id_photo_path(avail)
                if fp:
                    ud["su"]["data"]["id_photo"] = fp
                    ud["su"]["data"]["id_photo_id"] = avail["id"]
        if ud["su"]["data"].get("referral_code"):
            ud["await"] = "su_notes"
            await show_ready(update, context)
        else:
            await ask_referral(update, context)
    elif data in ("su:ref_last", "su:ref_skip"):
        if "su" not in ud:
            await reply(update, "This sign up has expired. Please start again.", kb_main(_uid_of(update)))
            return
        if data == "su:ref_last":
            last_ref = (store.get("last_referral") or "").strip()
            if last_ref:
                ud["su"]["data"]["referral_code"] = last_ref
        ud["await"] = "su_notes"
        await show_ready(update, context)
    elif data in ("su:rec_last", "su:rec_skip"):
        if "su" not in ud:
            await reply(update, "This sign up has expired. Please start again.", kb_main(_uid_of(update)))
            return
        s_now = store.load()
        dom = ud["su"].get("recipe_domain") or domain_of(ud["su"].get("url") or "")
        req = list(ud["su"].get("required_fields") or [])
        if data == "su:rec_last":
            _fill_auto_saved_data(
                ud["su"]["data"], s_now,
                domain=dom, required_fields=req, notes_out=ud["su"]["notes"]
            )
        else:
            if "card" in req and not ud["su"]["data"].get("card_number"):
                ud["su"]["data"].update(store.get_available_card(data=s_now) or {})
            if "id_photo" in req and not ud["su"]["data"].get("id_photo"):
                avail_id = store.get_available_id_photo(data=s_now)
                if avail_id:
                    fp = store.id_photo_path(avail_id, data=s_now)
                    if fp:
                        ud["su"]["data"]["id_photo"] = fp
                        ud["su"]["data"]["id_photo_id"] = avail_id["id"]
        await launch_job(update, context)
    elif data == "su:start":
        await launch_job(update, context)
    elif data == "su:cancel":
        ud.pop("su", None)
        ud.pop("su_pending_use_pb", None)
        ud["await"] = None
        await reply(update, "Cancelled.", kb_main(_uid_of(update)))
    elif data == "job:cancel":
        job = context.application.bot_data.get("job")
        if job and not job["task"].done():
            job["task"].cancel()
        else:
            await reply(update, "No sign up is running.", kb_main(_uid_of(update)))


# ---------------------------------------------------------------- text and photos

async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    text = update.message.text or ""
    ud = context.user_data

    # 1) a running job is waiting for an answer (code, password...)
    pb_job = context.application.bot_data.get("pb_job")
    if pb_job and pb_job.get("task") and not pb_job["task"].done() and is_admin(update):
        if pb_job.get("future") and not pb_job["future"].done():
            if pb_job.get("secret"):
                try:
                    await update.message.delete()
                except BadRequest:
                    pass
            pb_job["future"].set_result(("text", text.strip()))
            await delete_now(update.get_bot(), update.effective_chat.id, pb_job.pop("ask_ids", []))
            await reply(update, "✅ Received. Continuing in My Browser…", kind="temp")
            return
        # Live mid-task steering! Never drop to Main Menu while My Browser session is active.
        pb_job.setdefault("inbox", []).append(text.strip())
        await reply(update, "🧠 Got it Boss! Applying your instruction right away…", kind="temp")
        return

    job = context.application.bot_data.get("job")
    if job and job.get("future") and not job["future"].done():
        if job.get("secret"):
            try:
                await update.message.delete()
            except BadRequest:
                pass
        job["future"].set_result(text.strip())
        await delete_now(update.get_bot(), update.effective_chat.id, job.pop("ask_ids", []))
        await reply(update, "👍 Received. Continuing…", kind="temp")
        return

    waiting = ud.get("await")
    if waiting and PROMPT_MSGS.get(update.effective_chat.id):
        await delete_now(update.get_bot(), update.effective_chat.id,
                         [PROMPT_MSGS.pop(update.effective_chat.id)])
    if waiting == "pb_key":
        key = text.strip()
        try:
            await update.message.delete()
        except BadRequest:
            pass
        pb.pb_set("gemini_api_key", key)
        ud["await"] = None
        await reply(update, "✅ My Browser Gemini API key saved.", kind="temp")
        await show_pb_key_menu(update, context, edit=False)
    elif waiting in ("pb_model_main", "pb_model_backup"):
        slot = "main_model" if waiting.endswith("main") else "backup_model"
        pb.pb_set(slot, text.strip())
        ud["await"] = None
        await reply(update, f"✅ My Browser {slot.replace('_', ' ')} saved: <code>{esc(text.strip())}</code>", kind="temp")
        await show_pb_model_menu(update, context, edit=False)
    elif waiting == "pb_brain_add":
        ud.pop("await", None)
        pb.pb_brain_add(text.strip(), source="boss_manual")
        await reply(update, "🧠 Saved to AI Brain! I will remember this on all future tasks.", kind="temp")
        await show_pb_menu(update, context, edit=False)
    elif waiting == "pb_cdp":
        ud.pop("await", None)
        val = text.strip()
        await pb.close_browser()
        if val.lower() in ("off", "none", "clear", "disable"):
            pb.pb_set("cdp_url", "")
            await reply(update, "✅ Disconnected Real Chrome. Using built-in persistent profile.", kind="temp")
        else:
            if not val.startswith("http"):
                val = "http://" + val
            pb.pb_set("cdp_url", val)
            await reply(update, f"✅ Real Chrome CDP set to <code>{esc(val)}</code>.", kind="temp")
        await show_pb_menu(update, context, edit=False)
    elif waiting == "pb_cookies":
        ud.pop("await", None)
        try:
            await update.message.delete()
        except BadRequest:
            pass
        await _handle_pb_cookies_input(update, context, text)
    elif waiting == "pb_cmd":
        ud["await"] = None
        raw_cmd = text.strip()
        m_u = re.search(r"https?://[^\s)\]>\"']+", raw_cmd)
        s_url = m_u.group(0).rstrip(".,;)") if m_u else ""
        await launch_pb_job(update, context, goal=raw_cmd, start_url=s_url)
    elif waiting == "pb_rec_name":
        draft = ud.setdefault("pb_rec_draft", {"name": "", "url": "", "instructions": "", "ai_plan": "", "photos": []})
        draft["name"] = text.strip()[:50]
        ud["await"] = "pb_rec_url"
        await reply(
            update,
            f"📌 Recipe: <b>{esc(draft['name'])}</b>\n\n"
            "🔗 Send the starting website link (or type <code>skip</code> to start from whichever page is open).",
            M([[B("❌ Cancel", callback_data="pb:rec:cancel")]]),
            kind="prompt",
        )
    elif waiting == "pb_rec_url":
        draft = ud.setdefault("pb_rec_draft", {"name": "Recipe", "url": "", "instructions": "", "ai_plan": "", "photos": []})
        if text.strip().lower() in ("skip", "none", "-"):
            draft["url"] = ""
        else:
            u = normalize_url(text)
            if not u:
                m_u = re.search(r"https?://[^\s)\]>\"']+", text)
                u = normalize_url(m_u.group(0).rstrip(".,;)")) if m_u else ""
            draft["url"] = u or ""
        ud["await"] = "pb_rec_inst"
        await reply(
            update,
            "📝 Now write the instructions for this recipe (English, Bengali, or Banglish — write naturally!).",
            M([[B("❌ Cancel", callback_data="pb:rec:cancel")]]),
            kind="prompt",
        )
    elif waiting == "pb_rec_inst":
        draft = ud.setdefault("pb_rec_draft", {"name": "Recipe", "url": "", "instructions": "", "ai_plan": "", "photos": []})
        draft["instructions"] = text.strip()
        ud["await"] = "pb_rec_photos"
        await reply(
            update,
            "📸 <b>Optional: Send Marked Screenshots</b>\n\n"
            "Send 1 or more marked screenshots, or tap <b>🤖 Analyze &amp; Review</b> below.",
            M([
                [B("🤖 Analyze & Review", callback_data="pb:rec:analyze")],
                [B("❌ Cancel", callback_data="pb:rec:cancel")],
            ]),
            kind="prompt",
        )
    elif waiting == "pb_rec_photos":
        draft = ud.get("pb_rec_draft")
        if draft is not None:
            draft["instructions"] = (draft.get("instructions", "") + "\n" + text.strip()).strip()
        await reply(
            update,
            "📝 Extra note added. Send screenshots or tap <b>🤖 Analyze &amp; Review</b>.",
            M([
                [B("🤖 Analyze & Review", callback_data="pb:rec:analyze")],
                [B("❌ Cancel", callback_data="pb:rec:cancel")],
            ]),
            kind="prompt",
        )
    elif waiting == "pb_rec_clarify":
        draft = ud.pop("pb_rec_draft", None)
        ud["await"] = None
        if draft and draft.get("name"):
            draft["instructions"] = (draft.get("instructions", "") + "\n\nClarification: " + text.strip()).strip()
            pb.pb_save_recipe(
                draft["name"],
                draft.get("url", ""),
                draft["instructions"],
                ai_plan=draft.get("ai_plan", ""),
                guide_images_bytes=draft.get("photos") or [],
            )
            pb.pb_set("active_recipe", draft["name"])
            await reply(update, f"✅ Recipe <b>{esc(draft['name'])}</b> saved &amp; set Active!", kind="temp")
        await show_pb_recipe_menu(update, context, edit=False)
    elif waiting == "key":
        await handle_key_text(update, context, text)
    elif waiting in ("model_main", "model_backup"):
        await handle_model_text(update, context, text, waiting.split("_")[1])
    elif waiting == "gmailotp_set":
        await handle_gmail_otp_text(update, context, text)
    elif waiting == "email_add":
        await _handle_emails_input(update, context, text, mode="add")
    elif waiting == "email_rem":
        await _handle_emails_input(update, context, text, mode="rem")
    elif waiting == "card_add":
        await handle_cards_add_text(update, context, text)
    elif waiting == "proxy":
        await handle_proxy_text(update, context, text)
    elif waiting == "guide":
        await handle_guide_text(update, context, text)
    elif waiting == "rec_url":
        url = normalize_url(text)
        embedded_inst = ""
        if not url:
            m_url = re.search(r"https?://[^\s)\]>\"']+", text)
            if m_url:
                url = normalize_url(m_url.group(0).rstrip(".,;)"))
                if url and len(text.strip().splitlines()) > 1:
                    embedded_inst = text.strip()
        if not url:
            await reply(update, "❌ That does not look like a valid link. Please send the website URL again, or tap Cancel.",
                        M([[B("❌ Cancel", callback_data="rec:cancel")]]), kind="prompt")
            return
        draft = ud.setdefault("rec_draft", {"url": "", "instructions": "", "ai_plan": "", "photos": []})
        draft["url"] = url
        if embedded_inst:
            draft["instructions"] = embedded_inst
            ud["await"] = "rec_photos"
            await reply(
                update,
                f"🔗 Site: <code>{esc(url)}</code>\n"
                "✅ Instructions captured automatically!\n\n"
                "📸 <b>Optional: Send Marked Screenshots</b>\n"
                "Send 1 or more marked screenshots, or tap <b>🤖 Analyze &amp; Review</b> below.",
                M([
                    [B("🤖 Analyze & Review", callback_data="rec:analyze")],
                    [B("❌ Cancel", callback_data="rec:cancel")],
                ]),
                kind="prompt",
            )
        else:
            ud["await"] = "rec_inst"
            await reply(
                update,
                f"🔗 Site: <code>{esc(url)}</code>\n\n"
                "📝 Now write how to sign up on this site (English, Bengali, or Banglish — write naturally!).\n"
                "<i>Gemini will automatically understand and convert it into clean step-by-step instructions.</i>",
                M([[B("❌ Cancel", callback_data="rec:cancel")]]),
                kind="prompt",
            )
    elif waiting == "rec_inst":
        draft = ud.setdefault("rec_draft", {"url": "", "instructions": "", "ai_plan": "", "photos": []})
        draft["instructions"] = text.strip()
        ud["await"] = "rec_photos"
        await reply(
            update,
            "📸 <b>Optional: Send Marked Screenshots</b>\n\n"
            "You can send 1 or more screenshots with colored circles/marks showing where to click.\n"
            "When ready (or to skip screenshots), tap <b>🤖 Analyze &amp; Review</b> below.",
            M([
                [B("🤖 Analyze & Review", callback_data="rec:analyze")],
                [B("❌ Cancel", callback_data="rec:cancel")],
            ]),
            kind="prompt",
        )
    elif waiting == "rec_photos":
        draft = ud.get("rec_draft")
        if draft is not None:
            draft["instructions"] = (draft.get("instructions", "") + "\n" + text.strip()).strip()
        await reply(
            update,
            "📝 Extra note added. Send marked screenshots or tap <b>🤖 Analyze &amp; Review</b>.",
            M([
                [B("🤖 Analyze & Review", callback_data="rec:analyze")],
                [B("❌ Cancel", callback_data="rec:cancel")],
            ]),
            kind="prompt",
        )
    elif waiting == "rec_clarify":
        draft = ud.get("rec_draft")
        if draft and draft.get("url"):
            draft["instructions"] = (draft.get("instructions", "") + "\n\nClarification: " + text.strip()).strip()
            dom = domain_of(draft["url"])
            store.save_custom_recipe(
                dom,
                draft["url"],
                draft["instructions"],
                ai_plan=draft.get("ai_plan", ""),
                guide_images_bytes=draft.get("photos") or [],
                required_fields=draft.get("required_fields"),
            )
            store.set("active_recipe", dom)
            store.set("last_url", draft["url"])
            ud.pop("rec_draft", None)
            ud["await"] = None
            await reply(update, f"✅ Clarification added! Recipe saved &amp; set as Active for <code>{esc(dom)}</code>.", kind="temp")
            await show_recipe_menu(update, context, edit=False)
        else:
            ud["await"] = None
            await show_recipe_menu(update, context, edit=False)
    elif waiting == "su_loop_count":
        raw_n = text.strip()
        if not raw_n.isdigit() or not (1 <= int(raw_n) <= 100):
            await reply(update, "❌ Please send a number between <b>1</b> and <b>100</b> (e.g. <code>20</code>), or /cancel",
                        kind="prompt")
            return
        pending_url = ud.pop("su_pending_url", None)
        pending_pb = bool(ud.pop("su_pending_use_pb", False))
        ud["await"] = None
        await start_signup_flow(update, context, url=pending_url, loop_count=int(raw_n), use_pb=pending_pb)
    elif waiting == "su_url":
        url = normalize_url(text)
        if not url:
            await reply(update, "❌ That does not look like a valid link. Please send it again, or /cancel",
                        kind="prompt")
            return
        store.set("last_url", url)
        ud["su"]["url"] = url
        s_now = store.load()
        next_em, rem = store.pop_next_email() if s_now.get("use_backup_emails", True) else (None, -1)
        if next_em:
            ud["su"]["email"] = next_em
            ud["su"]["from_pool"] = True
            await maybe_alert_low_emails(update.get_bot(), update.effective_chat.id, rem)
            s_now = store.load()
            if s_now.get("auto_saved_details"):
                _fill_auto_saved_data(ud["su"]["data"], s_now)
                await launch_job(update, context)
            else:
                await reply(update, f"📧 Using backup email: <code>{esc(next_em)}</code>", kind="temp")
                await ask_profile(update, context)
        else:
            ud["await"] = "su_email"
            await reply(update, "📧 Send the email address to sign up with.", kind="prompt")
    elif waiting == "su_email":
        email = text.strip()
        if not EMAIL_RE.match(email):
            await reply(update, "❌ That does not look like a valid email address. Please send it again, or /cancel",
                        kind="prompt")
            return
        ud["su"]["email"] = email
        s_now = store.load()
        rec_dom = ud["su"].get("recipe_domain") or ""
        req_f = ud["su"].get("required_fields") or []
        if s_now.get("auto_saved_details"):
            _fill_auto_saved_data(
                ud["su"]["data"], s_now,
                domain=rec_dom,
                required_fields=req_f if rec_dom else None,
                notes_out=ud["su"]["notes"],
            )
            await launch_job(update, context)
        elif rec_dom:
            await ask_recipe_details(update, context)
        else:
            await ask_profile(update, context)
    elif waiting == "su_recipe_details":
        await handle_recipe_details_text(update, context, text)
    elif waiting == "su_profile":
        await handle_profile_text(update, context, text)
    elif waiting == "su_card":
        await handle_card_text(update, context, text)
    elif waiting == "su_idphoto":
        await reply(
            update,
            "📷 Please send the ID card as a <b>photo</b> (or tap Use saved ID photo / Skip).",
            M(([[B("♻️ Use saved ID photo", callback_data="su:idphoto_last")]] if store.has_id_photo() else [])
              + [[B("⏭ Skip", callback_data="su:idphoto_skip")]]),
            kind="prompt",
        )
    elif waiting == "idphoto_add":
        await reply(
            update,
            "📷 Send one or more <b>ID photos</b> (or tap Done below).",
            M([[B("✅ Done / Back to ID Photos", callback_data="idphoto:menu")]]),
            kind="prompt",
        )
    elif waiting == "su_referral":
        await handle_referral_text(update, context, text)
    elif waiting == "su_notes":
        parse_notes(ud["su"], text)
        if any(k in pf.SECRET_KEYS for k in ud["su"]["data"]):
            try:
                await update.message.delete()
            except BadRequest:
                pass
        await show_ready(update, context)
    else:
        url = normalize_url(text) if re.match(r"^(https?://)?[\w-]+(\.[\w-]+)+(/\S*)?$", text.strip()) else None
        if url:
            await start_signup_flow(update, context, url)
        else:
            await reply(update, await render_main_text(context.application, _uid_of(update)), kb_main(_uid_of(update)))


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    if update.message.photo:
        f = await update.message.photo[-1].get_file()
    elif update.message.document:
        f = await update.message.document.get_file()
    else:
        return
    photo_bytes = bytes(await f.download_as_bytearray())
    ud = context.user_data

    # 1) Running job asked for an ID photo
    job = context.application.bot_data.get("job")
    if job and job.get("future") and not job["future"].done():
        path = store.save_id_photo(photo_bytes)
        job["future"].set_result(path)
        await delete_now(update.get_bot(), update.effective_chat.id, job.pop("ask_ids", []))
        await reply(update, "🪪 ID photo saved & received. Continuing…", kind="temp")
        return

    waiting = ud.get("await")
    if waiting and PROMPT_MSGS.get(update.effective_chat.id):
        await delete_now(update.get_bot(), update.effective_chat.id,
                         [PROMPT_MSGS.pop(update.effective_chat.id)])

    # 1b) Adding one or more marked reference screenshots to a custom recipe
    if waiting == "pb_rec_photos":
        draft = ud.setdefault("pb_rec_draft", {"name": "Recipe", "url": "", "instructions": "", "ai_plan": "", "photos": []})
        draft.setdefault("photos", []).append(photo_bytes)
        cnt = len(draft["photos"])
        await reply(
            update,
            f"📸 Saved marked screenshot <b>#{cnt}</b> for My Browser recipe. Send more or tap <b>🤖 Analyze &amp; Review</b>.",
            M([
                [B("🤖 Analyze & Review", callback_data="pb:rec:analyze")],
                [B("❌ Cancel", callback_data="pb:rec:cancel")],
            ]),
            kind="prompt",
        )
        return

    if waiting == "rec_photos":
        draft = ud.setdefault("rec_draft", {"url": "", "instructions": "", "ai_plan": "", "photos": []})
        draft.setdefault("photos", []).append(photo_bytes)
        cnt = len(draft["photos"])
        await reply(
            update,
            f"📸 Saved marked screenshot <b>#{cnt}</b>. Send more screenshots, or tap <b>🤖 Analyze &amp; Review</b>.",
            M([
                [B("🤖 Analyze & Review", callback_data="rec:analyze")],
                [B("❌ Cancel", callback_data="rec:cancel")],
            ]),
            kind="prompt",
        )
        return

    # 2) Adding one or more backup ID photos from main menu (stays in add mode until Done)
    if waiting == "idphoto_add":
        entry, total = store.add_id_photo(photo_bytes)
        await reply(
            update,
            f"✅ Saved as <b>ID Photo #{total}</b>. Send another backup photo, or tap Done.",
            M([[B("✅ Done / Back to ID Photos", callback_data="idphoto:menu")]]),
            kind="prompt",
        )
        return

    # 3) Saving ID photo during sign up setup
    if waiting == "su_idphoto" and "su" in ud:
        entry, total = store.add_id_photo(photo_bytes)
        ud["su"]["data"]["id_photo"] = store.id_photo_path(entry)
        ud["su"]["data"]["id_photo_id"] = entry["id"]
        await reply(update, f"✅ Saved as ID Photo #{total} for this & future sign ups.", kind="temp")
        if ud["su"]["data"].get("referral_code"):
            ud["await"] = "su_notes"
            await show_ready(update, context)
        else:
            await ask_referral(update, context)
        return

    # 4) Reference screenshot on Ready screen
    if waiting == "su_notes" and "su" in ud:
        ud["su"]["hint"] = photo_bytes
        if update.message.caption:
            parse_notes(ud["su"], update.message.caption)
        await show_ready(update, context)
        return

    await reply(update, "Use 🪪 ID Photo from the menu to save your ID photo, or attach a screenshot during sign up.", kb_main(_uid_of(update)))


async def _handle_pb_cookies_input(update: Update, context: ContextTypes.DEFAULT_TYPE, raw_text: str):
    if not is_admin(update):
        return
    status = await update.effective_chat.send_message("🍪 Importing cookies into My Browser & opening Gmail…")
    try:
        cnt, shot, url = await pb.import_cookies(context.application.bot_data["pw"], raw_text, headless=HEADLESS)
        try:
            await status.delete()
        except Exception:  # noqa: BLE001
            pass
        cap = f"✅ <b>Imported {cnt} cookies</b> into My Browser!\n🔗 <code>{esc(url[:140])}</code>"
        kb = M([[B("🖥️ My Browser", callback_data="pb:menu")], [B("◀️ Main Menu", callback_data="menu")]])
        if shot:
            await update.effective_chat.send_photo(shot, caption=cap, parse_mode=ParseMode.HTML, reply_markup=kb)
        else:
            await update.effective_chat.send_message(cap, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception as e:  # noqa: BLE001
        try:
            await status.delete()
        except Exception:  # noqa: BLE001
            pass
        await reply(
            update,
            f"❌ Cookie import failed: <code>{esc(str(e)[:250])}</code>\nMake sure it is valid Cookie-Editor JSON or raw cookie text (name=value; ...).",
            M([[B("🍪 Try Again", callback_data="pb:cookies")], [B("🖥️ My Browser", callback_data="pb:menu")]]),
        )


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    doc = update.message.document
    if not doc:
        return
    ud = context.user_data
    waiting = ud.get("await")
    if waiting == "pb_cookies" and is_admin(update):
        ud.pop("await", None)
        if PROMPT_MSGS.get(update.effective_chat.id):
            await delete_now(update.get_bot(), update.effective_chat.id, [PROMPT_MSGS.pop(update.effective_chat.id)])
        f = await doc.get_file()
        raw_bytes = bytes(await f.download_as_bytearray())
        try:
            await update.message.delete()
        except BadRequest:
            pass
        raw_text = raw_bytes.decode("utf-8", errors="ignore")
        await _handle_pb_cookies_input(update, context, raw_text)
        return
    if waiting not in ("email_add", "email_rem"):
        await reply(
            update,
            "📄 To add or remove emails from a file, open <b>📧 Backup Emails</b> first and tap Add or Remove.",
            M([[B("📧 Backup Emails", callback_data="email:menu")], [B("◀️ Main Menu", callback_data="menu")]]),
        )
        return
    if PROMPT_MSGS.get(update.effective_chat.id):
        await delete_now(update.get_bot(), update.effective_chat.id, [PROMPT_MSGS.pop(update.effective_chat.id)])
    f = await doc.get_file()
    raw_bytes = bytes(await f.download_as_bytearray())
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raw_text = raw_bytes.decode("latin-1", errors="ignore")
    await _handle_emails_input(update, context, raw_text, mode="add" if waiting == "email_add" else "rem")


# ---------------------------------------------------------------- startup

async def on_startup(app: Application):
    app.bot_data["pw"] = await async_playwright().start()
    app.create_task(proxy_maintenance(app))
    await app.bot.set_my_commands([
        BotCommand("menu", "Main menu"),
        BotCommand("signup", "New sign up"),
        BotCommand("cancel", "Cancel the current task"),
        BotCommand("models", "Model list"),
        BotCommand("proxy", "Proxy / IP settings"),
        BotCommand("accounts", "Download saved accounts file"),
        BotCommand("status", "Status"),
        BotCommand("myid", "Show my Telegram ID"),
    ])
    for uid in ALLOWED:
        try:
            delete_later(await app.bot.send_message(uid, "🟢 Bot is online. Send /menu to begin."), INFO_DELETE)
        except Exception:  # noqa: BLE001 - user may not have started the bot yet
            pass
    log.info("Bot started. Allowed users: %s", ALLOWED or "none (setup mode)")


async def on_shutdown(app: Application):
    await pb.close_browser()
    await pb.close_browser()
    pw = app.bot_data.get("pw")
    if pw:
        await pw.stop()


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled error", exc_info=context.error)


_instance_lock = None


def _release_instance_lock():
    global _instance_lock
    if _instance_lock is not None:
        try:
            _instance_lock.close()
        except Exception:  # noqa: BLE001
            pass
        _instance_lock = None


async def _restart_process(app: Application, *, factory_reset: bool = False):
    """Cleanly stop any active job/browser, optionally wipe all data/, and relaunch the bot."""
    await asyncio.sleep(0.4)
    job = app.bot_data.get("job")
    if job and job.get("task") and not job["task"].done():
        job["task"].cancel()
        try:
            await asyncio.wait_for(asyncio.shield(job["task"]), timeout=4.0)
        except Exception:  # noqa: BLE001
            pass
    app.bot_data["job"] = None
    app.bot_data.pop("models_cache", None)
    if factory_reset:
        try:
            store.factory_reset()
        except Exception:  # noqa: BLE001
            log.exception("factory_reset failed")
    pw = app.bot_data.get("pw")
    if pw:
        try:
            await pw.stop()
        except Exception:  # noqa: BLE001
            pass
        app.bot_data["pw"] = None
    _release_instance_lock()
    await asyncio.sleep(0.3)
    cmd = [sys.executable] + sys.argv
    if os.name == "nt":
        subprocess.Popen(cmd, cwd=str(store.BASE_DIR))
        os._exit(0)
    else:
        os.execv(sys.executable, cmd)


def single_instance() -> bool:
    """Two copies polling the same bot token fight each other; allow only one."""
    global _instance_lock
    for attempt in range(8):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if os.name != "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 47653))
            _instance_lock = sock
            return True
        except OSError:
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass
            if attempt < 7:
                time.sleep(0.5)
    return False


def main():
    if not TOKEN:
        log.error("BOT_TOKEN is missing. Put BOT_TOKEN=... in the .env file.")
        sys.exit(1)
    if not single_instance():
        log.error("The bot is already running (another copy is open). Exiting.")
        sys.exit(0)
    app = (Application.builder().token(TOKEN).concurrent_updates(True)
           .post_init(on_startup).post_shutdown(on_shutdown).build())
    app.add_handler(CommandHandler(["start", "menu"], cmd_start))
    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("signup", cmd_signup))
    app.add_handler(CommandHandler("models", cmd_models))
    app.add_handler(CommandHandler("proxy", cmd_proxy))
    app.add_handler(CommandHandler(["useproxy", "testproxy", "delproxy"], cmd_proxy_number))
    app.add_handler(CommandHandler("accounts", cmd_accounts))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_photo))
    app.add_handler(MessageHandler(filters.Document.ALL & ~filters.Document.IMAGE, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()