"""Telegram bot: menus, settings and running sign up jobs.

Start with:  python bot.py   (or the start scripts for Windows)
"""
import asyncio
import html
import logging
import os
import re
import socket
import sys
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
from agent import SignupJob, domain_of

load_dotenv(store.BASE_DIR / ".env")
TOKEN = os.getenv("BOT_TOKEN", "").strip()
ALLOWED = {int(x) for x in re.split(r"[,\s]+", os.getenv("ALLOWED_USER_IDS", "")) if x.strip().isdigit()}
HEADLESS = os.getenv("HEADLESS", "true").strip().lower() not in ("0", "false", "no")
MAX_STEPS = int(os.getenv("MAX_STEPS", "30") or 30)
ANSWER_TIMEOUT = 600  # seconds the bot waits for a code / answer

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
NOTE_KEYS = {
    "password": "password", "pass": "password", "পাসওয়ার্ড": "password",
    "name": "name", "নাম": "name", "first name": "first_name", "first_name": "first_name",
    "last name": "last_name", "last_name": "last_name", "username": "username",
    "ইউজারনেম": "username", "phone": "phone", "ফোন": "phone",
}


def esc(s) -> str:
    return html.escape(str(s or ""))


# ---------------------------------------------------------------- keyboards

def kb_main():
    return M([
        [B("🚀 নতুন সাইন আপ", callback_data="su:new")],
        [B("🔑 Gemini API key", callback_data="key:menu"), B("🤖 মডেল", callback_data="model:menu")],
        [B("🌐 প্রক্সি / IP", callback_data="proxy:menu"), B("📚 রেসিপি", callback_data="rec:menu")],
        [B("📊 স্ট্যাটাস", callback_data="status"), B("❓ সাহায্য", callback_data="help")],
    ])


def kb_back():
    return M([[B("◀️ প্রধান মেনু", callback_data="menu")]])


def kb_job():
    return M([[B("⛔ সাইন আপ বাতিল", callback_data="job:cancel")]])


# ---------------------------------------------------------------- helpers

async def reply(update: Update, text: str, kb=None, edit: bool = False):
    """Edit the menu message when a button was pressed, otherwise send a new one."""
    if edit and update.callback_query:
        try:
            await update.callback_query.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
    await update.effective_chat.send_message(
        text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)


def allowed(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in ALLOWED)


async def deny(update: Update):
    uid = update.effective_user.id if update.effective_user else "?"
    if not ALLOWED:
        text = (f"⚙️ সেটআপ বাকি। আপনার টেলিগ্রাম আইডি: <code>{uid}</code>\n\n"
                f"পিসিতে বটের ফোল্ডারের <b>.env</b> ফাইলে লিখুন:\n"
                f"<code>ALLOWED_USER_IDS={uid}</code>\nতারপর বট আবার চালু করুন।")
    else:
        text = f"⛔ এই বট ব্যবহারের অনুমতি নেই। আপনার আইডি: <code>{uid}</code>"
    if update.callback_query:
        await update.callback_query.answer()
    if update.effective_chat:
        await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML)


def status_text() -> str:
    s = store.load()
    proxy = store.active_proxy_string()
    return (
        "📊 <b>স্ট্যাটাস</b>\n"
        f"🔑 API key: {'✅ বসানো আছে' if s['gemini_api_key'] else '❌ নেই'}\n"
        f"🤖 মূল মডেল: <code>{esc(s['main_model']) or 'নেই'}</code>\n"
        f"🛟 ব্যাকআপ মডেল: <code>{esc(s['backup_model']) or 'নেই'}</code>\n"
        f"🌐 প্রক্সি: {esc(br.mask_proxy(proxy)) if proxy else 'বন্ধ (বাসার ইন্টারনেট)'}\n"
        f"📚 রেসিপি: {len(store.list_recipes())}টা সাইট, {'চালু' if s['use_recipes'] else 'বন্ধ'}\n"
        f"🖥 ব্রাউজার: {'লুকানো (headless)' if HEADLESS else 'স্ক্রিনে দেখা যাবে'}"
    )


def main_text() -> str:
    return "🏠 <b>প্রধান মেনু</b>\n\n" + status_text()


HELP = (
    "❓ <b>কীভাবে ব্যবহার করবেন</b>\n\n"
    "1. 🔑 <b>Gemini API key</b> বসান (aistudio.google.com থেকে ফ্রি পাওয়া যায়)।\n"
    "2. 🤖 <b>মডেল</b> মেনুতে তালিকা দেখুন, পছন্দের মডেলের বাটনে চাপ দিলে নাম কপি হবে, "
    "তারপর <b>মূল মডেল সেট</b> চেপে পেস্ট করুন। চাইলে ব্যাকআপ মডেলও দিন: মূল মডেলের লিমিট শেষ হলে বট নিজেই ব্যাকআপে যাবে।\n"
    "3. 🚀 <b>নতুন সাইন আপ</b>: লিংক, তারপর ইমেইল দিন। চাইলে নির্দেশনা বা স্ক্রিনশট দিন, তারপর শুরু।\n"
    "4. কোড লাগলে বট জিজ্ঞেস করবে, আপনি কোডটা পাঠাবেন। শেষে স্ক্রিনশট আসবে।\n\n"
    "<b>নির্দেশনায় আগে থেকে তথ্য দিতে চাইলে</b> আলাদা লাইনে লিখুন:\n"
    "<code>password: MyPass123</code>\n<code>name: Rahim Uddin</code>\n\n"
    "সরাসরি একটা লিংক পাঠালেও সাইন আপ শুরু হবে।\n\n"
    "কমান্ড: /menu /signup /cancel /models /proxy /status /myid"
)


# ---------------------------------------------------------------- Gemini with fallback

def make_think(progress):
    async def think(system, parts):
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
                        await progress("⏳ Gemini-এর লিমিটে আটকেছে, ৩০ সেকেন্ড অপেক্ষা করছি")
                        await asyncio.sleep(30)
                        continue
                    break
                except httpx.HTTPError as e:
                    last = e
                    await asyncio.sleep(4)
            if i < len(models) - 1:
                await progress(f"🛟 মূল মডেলে সমস্যা, ব্যাকআপ মডেলে যাচ্ছি ({models[i + 1]})")
        raise RuntimeError(f"Gemini কাজ করছে না: {last}")
    return think


# ---------------------------------------------------------------- commands

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    context.user_data["await"] = None
    await reply(update, main_text(), kb_main())


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_chat.send_message(
        f"আপনার টেলিগ্রাম আইডি: <code>{update.effective_user.id}</code>", parse_mode=ParseMode.HTML)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    await reply(update, status_text(), kb_back())


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    context.user_data["await"] = None
    context.user_data.pop("su", None)
    job = context.application.bot_data.get("job")
    if job and not job["task"].done():
        job["task"].cancel()
        await reply(update, "⛔ চলমান সাইন আপ বাতিল করছি…")
    else:
        await reply(update, "ঠিক আছে, বাতিল।", kb_main())


async def cmd_signup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    await start_signup_flow(update, context)


async def cmd_models(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    await show_model_list(update, context)


async def cmd_proxy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    await show_proxy_menu(update, context)


# ---------------------------------------------------------------- API key

async def show_key_menu(update, context, edit=True):
    key = store.get("gemini_api_key")
    shown = f"<code>{esc(key[:6])}…{esc(key[-4:])}</code>" if key else "❌ এখনো বসানো হয়নি"
    text = ("🔑 <b>Gemini API key</b>\n\n"
            f"বর্তমান key: {shown}\n\n"
            "নতুন key পাবেন aistudio.google.com/apikey থেকে।")
    kb = M([[B("✏️ key বসান / বদলান", callback_data="key:set")],
            [B("🗑 key মুছুন", callback_data="key:del")],
            [B("◀️ প্রধান মেনু", callback_data="menu")]])
    await reply(update, text, kb, edit)


async def handle_key_text(update, context, text):
    try:
        await update.message.delete()   # don't leave the key sitting in the chat
    except BadRequest:
        pass
    msg = await update.effective_chat.send_message("⏳ key পরীক্ষা করছি…")
    try:
        models = await gemini.list_models(text.strip())
    except (gemini.GeminiError, httpx.HTTPError) as e:
        await msg.edit_text(f"❌ key কাজ করছে না: {esc(e)}\n\nআবার পাঠান, বা /cancel", parse_mode=ParseMode.HTML)
        return
    store.set("gemini_api_key", text.strip())
    context.application.bot_data["models_cache"] = models
    context.user_data["await"] = None
    usable = sum(1 for m in models if gemini.describe_model(m)[0])
    await msg.edit_text(
        f"✅ key সেভ হয়েছে (নিরাপত্তার জন্য আপনার মেসেজটা মুছে দিয়েছি)।\n"
        f"এই key-তে মোট {len(models)}টা মডেল, এর মধ্যে এই কাজে চলবে {usable}টা।",
        reply_markup=M([[B("📋 মডেলের তালিকা দেখুন", callback_data="model:list")],
                        [B("◀️ প্রধান মেনু", callback_data="menu")]]))


# ---------------------------------------------------------------- models

async def show_model_menu(update, context, edit=True):
    s = store.load()
    text = ("🤖 <b>মডেল</b>\n\n"
            f"মূল মডেল (সব কাজ এটা দিয়ে): <code>{esc(s['main_model']) or 'নেই'}</code>\n"
            f"ব্যাকআপ মডেল (মূলটার লিমিট শেষ হলে): <code>{esc(s['backup_model']) or 'নেই'}</code>\n\n"
            "<b>কোনটা কখন</b>\n"
            "• <b>flash</b>: মূল মডেল হিসেবে সেরা, দ্রুত আর যথেষ্ট বুদ্ধিমান\n"
            "• <b>flash-lite</b>: আরও দ্রুত, ফ্রি লিমিট বেশি; সহজ সাইটে বা ব্যাকআপে\n"
            "• <b>pro</b>: সবচেয়ে বুদ্ধিমান কিন্তু ধীর, ফ্রি লিমিট কম; কঠিন সাইটে\n"
            "• নামের শেষে preview থাকলে যেকোনো সময় বন্ধ হতে পারে")
    kb = M([[B("📋 মডেলের তালিকা", callback_data="model:list")],
            [B("⭐ মূল মডেল সেট", callback_data="model:set_main"),
             B("🛟 ব্যাকআপ সেট", callback_data="model:set_backup")],
            [B("🧪 মডেল টেস্ট", callback_data="model:test"),
             B("🚫 ব্যাকআপ বাদ", callback_data="model:clear_backup")],
            [B("◀️ প্রধান মেনু", callback_data="menu")]])
    await reply(update, text, kb, edit)


async def fetch_models(context, force=False):
    key = store.get("gemini_api_key")
    if not key:
        raise gemini.GeminiError("আগে Gemini API key বসান")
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
        await chat.send_message(f"❌ {esc(e)}", parse_mode=ParseMode.HTML,
                                reply_markup=M([[B("🔑 API key", callback_data="key:menu")]]))
        return
    good, bad = [], []
    for m in models:
        ok, note = gemini.describe_model(m)
        (good if ok else bad).append((gemini.short_name(m["name"]), note))
    good.sort(key=lambda x: x[0], reverse=True)

    lines = ["📋 <b>এই key-তে যত মডেল আছে</b>",
             "নামের ওপর চাপ দিলে, বা নিচের 📋 বাটনে চাপ দিলে নাম কপি হবে।", "",
             f"✅ <b>এই কাজে চলবে ({len(good)})</b>"]
    lines += [f"<code>{esc(n)}</code>\n   {esc(note)}" for n, note in good]
    lines += ["", f"⛔ <b>এই কাজে চলবে না ({len(bad)})</b>"]
    lines += [f"<code>{esc(n)}</code>" for n, _ in sorted(bad)]

    chunk = ""
    for line in lines:
        if len(chunk) + len(line) > 3800:
            await chat.send_message(chunk, parse_mode=ParseMode.HTML)
            chunk = ""
        chunk += line + "\n"
    rows = [[B(f"📋 {n}", copy_text=CopyTextButton(text=n))] for n, _ in good[:40]]
    rows.append([B("⭐ মূল মডেল সেট", callback_data="model:set_main"),
                 B("🛟 ব্যাকআপ সেট", callback_data="model:set_backup")])
    rows.append([B("◀️ প্রধান মেনু", callback_data="menu")])
    await chat.send_message(chunk, parse_mode=ParseMode.HTML, reply_markup=M(rows))


async def handle_model_text(update, context, text, slot):
    name = gemini.short_name(text.strip().strip("`").strip())
    msg = await update.effective_chat.send_message(f"⏳ <code>{esc(name)}</code> পরীক্ষা করছি…",
                                                   parse_mode=ParseMode.HTML)
    try:
        models = await fetch_models(context)
        names = {gemini.short_name(m["name"]) for m in models}
        if name not in names:
            await msg.edit_text("❌ এই নামে কোনো মডেল এই key-তে নেই। তালিকা থেকে কপি করে আবার পাঠান, বা /cancel",
                                reply_markup=M([[B("📋 মডেলের তালিকা", callback_data="model:list")]]))
            return
        await gemini.quick_test(store.get("gemini_api_key"), name)
    except (gemini.GeminiError, httpx.HTTPError) as e:
        await msg.edit_text(f"❌ মডেলটা কাজ করছে না: {esc(e)}\nঅন্য মডেল পাঠান, বা /cancel",
                            parse_mode=ParseMode.HTML)
        return
    store.set("main_model" if slot == "main" else "backup_model", name)
    context.user_data["await"] = None
    label = "মূল মডেল" if slot == "main" else "ব্যাকআপ মডেল"
    await msg.edit_text(f"✅ {label} সেট হয়েছে: <code>{esc(name)}</code>", parse_mode=ParseMode.HTML,
                        reply_markup=M([[B("🤖 মডেল মেনু", callback_data="model:menu")],
                                        [B("◀️ প্রধান মেনু", callback_data="menu")]]))


async def test_models(update, context):
    s = store.load()
    lines = ["🧪 <b>মডেল টেস্ট</b>"]
    for label, name in (("মূল", s["main_model"]), ("ব্যাকআপ", s["backup_model"])):
        if not name:
            lines.append(f"{label}: সেট করা নেই")
            continue
        try:
            await gemini.quick_test(s["gemini_api_key"], name)
            lines.append(f"{label}: <code>{esc(name)}</code> ✅ কাজ করছে")
        except (gemini.GeminiError, httpx.HTTPError) as e:
            lines.append(f"{label}: <code>{esc(name)}</code> ❌ {esc(str(e)[:150])}")
    await update.effective_chat.send_message("\n".join(lines), parse_mode=ParseMode.HTML,
                                             reply_markup=M([[B("🤖 মডেল মেনু", callback_data="model:menu")]]))


# ---------------------------------------------------------------- proxies

async def show_proxy_menu(update, context, edit=False):
    s = store.load()
    proxies, active = s["proxies"], s["active_proxy"]
    lines = ["🌐 <b>প্রক্সি / IP</b>", ""]
    lines.append("এখন চলছে: " + (f"প্রক্সি {active + 1}" if active is not None and active < len(proxies)
                                  else "🏠 বাসার ইন্টারনেট (প্রক্সি বন্ধ)"))
    lines.append("")
    if proxies:
        for i, p in enumerate(proxies):
            mark = "✅" if i == active else "▫️"
            lines.append(f"{mark} {i + 1}. <code>{esc(br.mask_proxy(p))}</code>")
    else:
        lines.append("কোনো প্রক্সি সেভ করা নেই।")
    rows = []
    for i in range(len(proxies)):
        rows.append([B(f"✅ {i + 1} চালু", callback_data=f"proxy:use:{i}"),
                     B(f"🧪 {i + 1} টেস্ট", callback_data=f"proxy:test:{i}"),
                     B(f"🗑 {i + 1}", callback_data=f"proxy:del:{i}")])
    rows.append([B("➕ প্রক্সি যোগ", callback_data="proxy:add"),
                 B("🏠 প্রক্সি বন্ধ", callback_data="proxy:off")])
    rows.append([B("🔎 এখন কোন IP দেখা যাচ্ছে", callback_data="proxy:ip")])
    rows.append([B("◀️ প্রধান মেনু", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit)


async def ip_report(context, raw: str | None) -> str:
    proxy = br.parse_proxy(raw) if raw else None
    info = await br.check_ip(context.application.bot_data["pw"], proxy, HEADLESS)
    where = ", ".join(x for x in (info.get("city"), info.get("region"), info.get("country")) if x)
    org = info.get("org", "")
    return (f"IP: <code>{esc(info.get('ip'))}</code>"
            + (f"\nজায়গা: {esc(where)}" if where else "")
            + (f"\nকোম্পানি: {esc(org)}" if org else ""))


async def proxy_test(update, context, idx):
    proxies = store.get("proxies")
    raw = proxies[idx] if idx is not None and idx < len(proxies) else None
    label = f"প্রক্সি {idx + 1}" if raw else "বাসার ইন্টারনেট"
    msg = await update.effective_chat.send_message(f"⏳ {label} পরীক্ষা করছি…")
    try:
        text = f"✅ {label} কাজ করছে।\nসাইটগুলো যা দেখবে:\n" + await ip_report(context, raw)
    except Exception as e:  # noqa: BLE001
        text = f"❌ {label} কাজ করছে না: {esc(str(e)[:200])}"
    await msg.edit_text(text, parse_mode=ParseMode.HTML,
                        reply_markup=M([[B("🌐 প্রক্সি মেনু", callback_data="proxy:menu")]]))


async def handle_proxy_text(update, context, text):
    added, errors = [], []
    s = store.load()
    for line in [x.strip() for x in text.splitlines() if x.strip()]:
        try:
            br.parse_proxy(line)
            s["proxies"].append(line)
            added.append(line)
        except ValueError as e:
            errors.append(f"<code>{esc(line[:60])}</code>: {esc(e)}")
    try:
        await update.message.delete()   # contains proxy password
    except BadRequest:
        pass
    store.save(s)
    context.user_data["await"] = None
    out = []
    if added:
        out.append(f"✅ {len(added)}টা প্রক্সি যোগ হয়েছে (পাসওয়ার্ড থাকায় আপনার মেসেজটা মুছে দিয়েছি)।")
        out.append("চালু করতে প্রক্সি মেনুতে ✅ বাটন চাপুন, আগে 🧪 দিয়ে টেস্ট করে নিন।")
    if errors:
        out.append("❌ এগুলো বোঝা যায়নি:\n" + "\n".join(errors))
    await update.effective_chat.send_message(
        "\n".join(out) or "কিছু যোগ হয়নি।", parse_mode=ParseMode.HTML,
        reply_markup=M([[B("🌐 প্রক্সি মেনু", callback_data="proxy:menu")]]))


# ---------------------------------------------------------------- recipes

async def show_recipe_menu(update, context, edit=True):
    recs = store.list_recipes()
    on = store.get("use_recipes")
    lines = ["📚 <b>রেসিপি</b>",
             "কোনো সাইটে সাইন আপ সফল হলে ধাপগুলো সেভ হয়। পরেরবার একই সাইটে AI ছাড়াই দ্রুত চলে, "
             "কোথাও না মিললে বাকিটা AI করে।", "",
             f"অবস্থা: {'✅ চালু' if on else '⛔ বন্ধ'}", ""]
    rows = []
    if recs:
        for i, (domain, n) in enumerate(recs):
            lines.append(f"{i + 1}. {esc(domain)} ({n} ধাপ)")
            rows.append([B(f"🗑 {i + 1}. {domain[:30]}", callback_data=f"rec:del:{i}")])
    else:
        lines.append("এখনো কোনো রেসিপি নেই।")
    rows.append([B("⛔ রেসিপি বন্ধ করুন" if on else "✅ রেসিপি চালু করুন", callback_data="rec:toggle")])
    rows.append([B("◀️ প্রধান মেনু", callback_data="menu")])
    await reply(update, "\n".join(lines), M(rows), edit)


# ---------------------------------------------------------------- sign up flow

async def start_signup_flow(update, context, url: str | None = None):
    job = context.application.bot_data.get("job")
    if job and not job["task"].done():
        await reply(update, "⏳ একটা সাইন আপ এখনো চলছে। শেষ হওয়া পর্যন্ত অপেক্ষা করুন, বা /cancel")
        return
    s = store.load()
    if not s["gemini_api_key"] or not s["main_model"]:
        await reply(update, "⚠️ আগে Gemini API key আর মূল মডেল সেট করুন।",
                    M([[B("🔑 API key", callback_data="key:menu"), B("🤖 মডেল", callback_data="model:menu")]]))
        return
    context.user_data["su"] = {"url": None, "email": None, "notes": [], "data": {}, "hint": None}
    if url:
        context.user_data["su"]["url"] = url
        context.user_data["await"] = "su_email"
        await reply(update, f"🔗 সাইট: {esc(url)}\n\n📧 কোন ইমেইল দিয়ে সাইন আপ করব? ইমেইলটা পাঠান।")
    else:
        context.user_data["await"] = "su_url"
        await reply(update, "🔗 যে সাইটে অ্যাকাউন্ট খুলবেন, তার লিংক পাঠান।\n(সাইন আপ পেজের লিংক হলে সবচেয়ে ভালো)")


def normalize_url(text: str) -> str | None:
    text = text.strip()
    if " " in text or "." not in text:
        return None
    if not re.match(r"^https?://", text, re.I):
        text = "https://" + text
    return text


async def show_ready(update, context):
    su = context.user_data["su"]
    extra = ", ".join(sorted(su["data"])) or "নেই"
    text = (f"🧾 <b>প্রস্তুত</b>\n🔗 {esc(su['url'])}\n📧 {esc(su['email'])}\n"
            f"📝 নির্দেশনা: {esc(' / '.join(su['notes'])) or 'নেই'}\n"
            f"🔐 আগে থেকে দেওয়া তথ্য: {esc(extra)}\n"
            f"🖼 স্ক্রিনশট: {'আছে' if su['hint'] else 'নেই'}\n\n"
            "আরও নির্দেশনা বা স্ক্রিনশট দিতে চাইলে এখন পাঠান। না হলে শুরু চাপুন।")
    await reply(update, text, M([[B("▶️ শুরু করুন", callback_data="su:start")],
                                 [B("❌ বাতিল", callback_data="su:cancel")]]))


def parse_notes(su: dict, text: str):
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^([^:：]{1,20})\s*[:：]\s*(.+)$", line)
        key = NOTE_KEYS.get(m.group(1).strip().lower()) if m else None
        if key:
            su["data"][key] = m.group(2).strip()
        else:
            su["notes"].append(line)


async def launch_job(update, context):
    su = context.user_data.pop("su", None)
    context.user_data["await"] = None
    if not su or not su.get("url") or not su.get("email"):
        await reply(update, "কিছু তথ্য বাকি। আবার 🚀 নতুন সাইন আপ থেকে শুরু করুন।", kb_main())
        return
    app = context.application
    chat_id = update.effective_chat.id
    job = {"future": None, "secret": False, "log": [], "msg": None, "chat_id": chat_id}
    job["task"] = app.create_task(run_job(app, job, su))
    app.bot_data["job"] = job


async def run_job(app: Application, job: dict, su: dict):
    bot = app.bot
    chat_id = job["chat_id"]
    domain = domain_of(su["url"])
    job["msg"] = await bot.send_message(chat_id, f"🚀 {domain} এ সাইন আপ শুরু হচ্ছে…", reply_markup=kb_job())

    async def progress(text: str):
        job["log"] = (job["log"] + [text])[-8:]
        body = f"🚀 <b>{esc(domain)}</b>\n\n" + "\n".join(esc(x) for x in job["log"])
        try:
            await job["msg"].edit_text(body, parse_mode=ParseMode.HTML, reply_markup=kb_job())
        except BadRequest:
            pass
        except Exception:  # noqa: BLE001 - progress is best effort
            log.exception("progress edit failed")

    async def ask(question: str, secret: bool) -> str:
        fut = asyncio.get_running_loop().create_future()
        job["future"], job["secret"] = fut, secret
        note = "\n<i>(পাঠানোর পর আপনার মেসেজটা মুছে দেব)</i>" if secret else ""
        await bot.send_message(chat_id, f"❓ {esc(question)}{note}", parse_mode=ParseMode.HTML,
                               reply_markup=kb_job())
        try:
            return await asyncio.wait_for(fut, ANSWER_TIMEOUT)
        except asyncio.TimeoutError:
            raise RuntimeError("১০ মিনিটের মধ্যে উত্তর আসেনি") from None
        finally:
            job["future"] = None

    try:
        raw = store.active_proxy_string()
        proxy = br.parse_proxy(raw) if raw else None
        if proxy:
            await progress("🌐 প্রক্সি পরীক্ষা করছি")
            try:
                await br.check_ip(app.bot_data["pw"], proxy, HEADLESS)
            except Exception as e:  # noqa: BLE001
                await bot.send_message(chat_id, f"❌ চালু থাকা প্রক্সি কাজ করছে না, তাই বাসার আইপি দিয়ে শুরু করিনি।\n{esc(str(e)[:200])}",
                                       parse_mode=ParseMode.HTML,
                                       reply_markup=M([[B("🌐 প্রক্সি মেনু", callback_data="proxy:menu")]]))
                return
        s = store.load()
        agent = SignupJob(
            app.bot_data["pw"], make_think(progress), ask, progress,
            url=su["url"], email=su["email"], data=su["data"], notes=" / ".join(su["notes"]),
            hint_image=su["hint"], proxy=proxy, headless=HEADLESS,
            use_recipes=s["use_recipes"], max_steps=MAX_STEPS,
        )
        result = await agent.run()
        head = "✅ <b>সফল</b>" if result.ok else "❌ <b>সম্পূর্ণ হয়নি</b>"
        caption = (f"{head}\n🔗 {esc(domain)}\n📧 {esc(su['email'])}\n💬 {esc(result.message)}"
                   + ("\n📚 রেসিপি সেভ হয়েছে, পরেরবার আরও দ্রুত হবে।" if result.recipe_saved else "")
                   + ("\n(সেভ করা রেসিপি ব্যবহার হয়েছে)" if result.used_recipe else ""))
        kb = M([[B("🚀 আরেকটা সাইন আপ", callback_data="su:new")], [B("◀️ প্রধান মেনু", callback_data="menu")]])
        if result.screenshot:
            await bot.send_photo(chat_id, result.screenshot, caption=caption[:1000],
                                 parse_mode=ParseMode.HTML, reply_markup=kb)
        else:
            await bot.send_message(chat_id, caption, parse_mode=ParseMode.HTML, reply_markup=kb)
    except asyncio.CancelledError:
        await bot.send_message(chat_id, "⛔ সাইন আপ বাতিল করা হয়েছে, ব্রাউজার বন্ধ।", reply_markup=kb_main())
        raise
    except Exception as e:  # noqa: BLE001
        log.exception("job failed")
        await bot.send_message(chat_id, f"❌ সমস্যা হয়েছে: {esc(str(e)[:300])}", parse_mode=ParseMode.HTML,
                               reply_markup=kb_main())
    finally:
        try:
            await job["msg"].edit_reply_markup(None)
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- button router

async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    q = update.callback_query
    data = q.data or ""
    await q.answer()
    ud = context.user_data

    if data == "menu":
        ud["await"] = None
        await reply(update, main_text(), kb_main(), edit=True)
    elif data == "status":
        await reply(update, status_text(), kb_back(), edit=True)
    elif data == "help":
        await reply(update, HELP, kb_back(), edit=True)

    elif data == "key:menu":
        await show_key_menu(update, context)
    elif data == "key:set":
        ud["await"] = "key"
        await reply(update, "✏️ Gemini API key পেস্ট করে পাঠান।\n(পাঠানোর পর মেসেজটা মুছে দেব)")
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
        label = "মূল" if slot == "main" else "ব্যাকআপ"
        await reply(update, f"✏️ {label} মডেলের নামটা পেস্ট করে পাঠান (যেমন তালিকা থেকে কপি করা নাম)।")
    elif data == "model:test":
        await test_models(update, context)
    elif data == "model:clear_backup":
        store.set("backup_model", "")
        await show_model_menu(update, context)

    elif data == "proxy:menu":
        await show_proxy_menu(update, context, edit=True)
    elif data == "proxy:add":
        ud["await"] = "proxy"
        await reply(update, "➕ প্রক্সি পাঠান। একসাথে কয়েকটা দিতে চাইলে প্রতি লাইনে একটা।\n\n"
                            "যেকোনো একটা ফরম্যাট:\n<code>http://user:pass@1.2.3.4:8080</code>\n"
                            "<code>1.2.3.4:8080:user:pass</code>\n<code>1.2.3.4:8080</code>\n"
                            "<code>socks5://1.2.3.4:1080</code> (পাসওয়ার্ড ছাড়া)")
    elif data == "proxy:off":
        store.set("active_proxy", None)
        await show_proxy_menu(update, context, edit=True)
    elif data == "proxy:ip":
        raw = store.active_proxy_string()
        idx = store.get("active_proxy") if raw else None
        await proxy_test(update, context, idx)
    elif data.startswith("proxy:"):
        _, op, n = data.split(":")
        i = int(n)
        s = store.load()
        if i >= len(s["proxies"]):
            await show_proxy_menu(update, context, edit=True)
            return
        if op == "use":
            s["active_proxy"] = i
            store.save(s)
            await show_proxy_menu(update, context, edit=True)
        elif op == "test":
            await proxy_test(update, context, i)
        elif op == "del":
            s["proxies"].pop(i)
            if s["active_proxy"] == i:
                s["active_proxy"] = None
            elif s["active_proxy"] is not None and s["active_proxy"] > i:
                s["active_proxy"] -= 1
            store.save(s)
            await show_proxy_menu(update, context, edit=True)

    elif data == "rec:menu":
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

    elif data == "su:new":
        await start_signup_flow(update, context)
    elif data == "su:start":
        await launch_job(update, context)
    elif data == "su:cancel":
        ud.pop("su", None)
        ud["await"] = None
        await reply(update, "বাতিল।", kb_main())
    elif data == "job:cancel":
        job = context.application.bot_data.get("job")
        if job and not job["task"].done():
            job["task"].cancel()
        else:
            await reply(update, "কোনো সাইন আপ চলছে না।", kb_main())


# ---------------------------------------------------------------- text and photos

async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    text = update.message.text or ""
    ud = context.user_data

    # 1) a running job is waiting for an answer (code, password...)
    job = context.application.bot_data.get("job")
    if job and job.get("future") and not job["future"].done():
        if job.get("secret"):
            try:
                await update.message.delete()
            except BadRequest:
                pass
        job["future"].set_result(text.strip())
        await update.effective_chat.send_message("👍 পেয়েছি, চালিয়ে যাচ্ছি…")
        return

    waiting = ud.get("await")
    if waiting == "key":
        await handle_key_text(update, context, text)
    elif waiting in ("model_main", "model_backup"):
        await handle_model_text(update, context, text, waiting.split("_")[1])
    elif waiting == "proxy":
        await handle_proxy_text(update, context, text)
    elif waiting == "su_url":
        url = normalize_url(text)
        if not url:
            await reply(update, "❌ এটা লিংক মনে হচ্ছে না। আবার পাঠান, বা /cancel")
            return
        ud["su"]["url"] = url
        ud["await"] = "su_email"
        await reply(update, "📧 কোন ইমেইল দিয়ে সাইন আপ করব? ইমেইলটা পাঠান।")
    elif waiting == "su_email":
        email = text.strip()
        if not EMAIL_RE.match(email):
            await reply(update, "❌ ইমেইলটা ঠিক মনে হচ্ছে না। আবার পাঠান, বা /cancel")
            return
        ud["su"]["email"] = email
        ud["await"] = "su_notes"
        await show_ready(update, context)
    elif waiting == "su_notes":
        parse_notes(ud["su"], text)
        if any(k == "password" for k in ud["su"]["data"]):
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
            await reply(update, main_text(), kb_main())


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    ud = context.user_data
    if ud.get("await") != "su_notes" or "su" not in ud:
        await reply(update, "স্ক্রিনশট শুধু সাইন আপের নির্দেশনা দেওয়ার সময় পাঠাবেন।", kb_main())
        return
    photo = update.message.photo[-1]
    f = await photo.get_file()
    ud["su"]["hint"] = bytes(await f.download_as_bytearray())
    if update.message.caption:
        parse_notes(ud["su"], update.message.caption)
    await show_ready(update, context)


# ---------------------------------------------------------------- startup

async def on_startup(app: Application):
    app.bot_data["pw"] = await async_playwright().start()
    await app.bot.set_my_commands([
        BotCommand("menu", "প্রধান মেনু"),
        BotCommand("signup", "নতুন সাইন আপ"),
        BotCommand("cancel", "চলমান কাজ বাতিল"),
        BotCommand("models", "মডেলের তালিকা"),
        BotCommand("proxy", "প্রক্সি / IP"),
        BotCommand("status", "স্ট্যাটাস"),
        BotCommand("myid", "আমার টেলিগ্রাম আইডি"),
    ])
    for uid in ALLOWED:
        try:
            await app.bot.send_message(uid, "🟢 বট চালু হয়েছে। /menu", )
        except Exception:  # noqa: BLE001 - user may not have started the bot yet
            pass
    log.info("Bot started. Allowed users: %s", ALLOWED or "none (setup mode)")


async def on_shutdown(app: Application):
    pw = app.bot_data.get("pw")
    if pw:
        await pw.stop()


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled error", exc_info=context.error)


_instance_lock = None


def single_instance() -> bool:
    """Two copies polling the same bot token fight each other; allow only one."""
    global _instance_lock
    _instance_lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        _instance_lock.bind(("127.0.0.1", 47653))
        return True
    except OSError:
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
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
