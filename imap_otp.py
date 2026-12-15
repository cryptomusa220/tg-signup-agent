"""Auto-fetch 6-digit verification codes from a single Gmail inbox via IMAP + App Password."""
import asyncio
import email
from email.header import decode_header
from email.message import Message
from email.utils import parsedate_to_datetime
import html
import imaplib
import re
import time

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
# Prefer 6-digit code near verification keywords
_KEYWORD_CODE_RE = re.compile(
    r"(?:code|otp|verification|verify|confirm|confirmation|passcode|pin|security)[^0-9]{0,40}(?<![#\d])(\d{6})(?!\d)",
    re.I,
)
_CODE_BEFORE_KW_RE = re.compile(
    r"(?<![#\d])(\d{6})(?!\d)[^0-9]{0,40}(?:is\s+your|verification|confirm|code|otp|expires)",
    re.I,
)
_ANY_6DIGIT_RE = re.compile(r"(?<![#\d])(\d{6})(?!\d)")


def _clean_app_password(pwd: str) -> str:
    return re.sub(r"\s+", "", str(pwd or "").strip())


def _decode_hdr(val: str | None) -> str:
    if not val:
        return ""
    parts = []
    for chunk, enc in decode_header(val):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(enc or "utf-8", errors="ignore"))
        else:
            parts.append(str(chunk))
    return "".join(parts)


def _extract_body(msg: Message) -> str:
    plain_parts = []
    html_parts = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            disp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            try:
                payload = part.get_payload(decode=True)
            except Exception:  # noqa: BLE001
                payload = None
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="ignore")
            except LookupError:
                text = payload.decode("utf-8", errors="ignore")
            if ctype == "text/plain":
                plain_parts.append(text)
            elif ctype == "text/html":
                html_parts.append(text)
    else:
        try:
            payload = msg.get_payload(decode=True)
            if payload:
                charset = msg.get_content_charset() or "utf-8"
                text = payload.decode(charset, errors="ignore")
                if (msg.get_content_type() or "").lower() == "text/html":
                    html_parts.append(text)
                else:
                    plain_parts.append(text)
        except Exception:  # noqa: BLE001
            pass

    if plain_parts:
        return "\n".join(plain_parts)
    if html_parts:
        raw_html = "\n".join(html_parts)
        # Strip style/script blocks before removing tags so CSS hex codes don't interfere
        raw_html = re.sub(r"<(style|script)[^>]*>.*?</\1>", " ", raw_html, flags=re.I | re.S)
        return _WS_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", raw_html)))
    return ""


def _extract_code(subject: str, body: str) -> str | None:
    combined = f"{subject}\n{body}"
    for rx in (_KEYWORD_CODE_RE, _CODE_BEFORE_KW_RE):
        m = rx.search(combined)
        if m:
            return m.group(1)
    # Check subject alone for a 6-digit code
    m = _ANY_6DIGIT_RE.search(subject)
    if m:
        return m.group(1)
    # Fallback: first standalone 6-digit code in body
    m = _ANY_6DIGIT_RE.search(body)
    if m:
        return m.group(1)
    return None


def _msg_timestamp(msg: Message) -> float | None:
    raw = msg.get("Date")
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            return time.mktime(dt.timetuple())
        return dt.timestamp()
    except Exception:  # noqa: BLE001
        return None


def _matches_target(msg: Message, target_low: str, body_low: str) -> bool:
    if not target_low:
        return True
    for hdr in ("To", "Delivered-To", "X-Original-To", "X-Forwarded-To", "Cc"):
        for val in msg.get_all(hdr, []):
            if target_low in _decode_hdr(val).lower():
                return True
    return target_low in body_low


def _test_connection_sync(gmail_address: str, app_password: str) -> tuple[bool, str]:
    addr = str(gmail_address or "").strip()
    pwd = _clean_app_password(app_password)
    if not addr or not pwd:
        return False, "Gmail address and App Password are required."
    imap = None
    try:
        imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=15)
        imap.login(addr, pwd)
        typ, _ = imap.select("INBOX", readonly=True)
        if typ != "OK":
            return False, "Logged in, but could not open INBOX."
        return True, f"Connected to {addr} successfully!"
    except imaplib.IMAP4.error as e:
        return False, f"Login failed: {e}"
    except Exception as e:  # noqa: BLE001
        return False, f"Connection error: {str(e)[:160]}"
    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:  # noqa: BLE001
                pass


def _search_once_sync(gmail_address: str, app_password: str, target_email: str, since_ts: float) -> str | None:
    addr = str(gmail_address or "").strip()
    pwd = _clean_app_password(app_password)
    target_low = str(target_email or "").strip().lower()
    min_ts = since_ts - 90.0  # allow minor clock skew, ignore older emails
    imap = None
    try:
        imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=15)
        imap.login(addr, pwd)
        for mailbox in ("INBOX", '"[Gmail]/All Mail"', '"[Gmail]/Spam"'):
            try:
                typ, _ = imap.select(mailbox, readonly=True)
                if typ != "OK":
                    continue
            except Exception:  # noqa: BLE001
                continue

            # 1) Try searching specifically for TO <target_email>
            ids: list[bytes] = []
            if target_low:
                try:
                    typ, data = imap.search(None, "TO", f'"{target_low}"')
                    if typ == "OK" and data and data[0]:
                        ids = data[0].split()[-8:]
                except Exception:  # noqa: BLE001
                    ids = []

            # 2) Fallback: check the 8 newest messages in this mailbox (handles forwarding / aliases)
            if not ids:
                try:
                    typ, data = imap.search(None, "ALL")
                    if typ == "OK" and data and data[0]:
                        ids = data[0].split()[-8:]
                except Exception:  # noqa: BLE001
                    continue

            # Check newest first: prefer exact target_email match, keep fallback if forwarded
            fallback_code = None
            for num in reversed(ids):
                try:
                    typ, msg_data = imap.fetch(num, "(RFC822)")
                    if typ != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                        continue
                    msg = email.message_from_bytes(msg_data[0][1])
                except Exception:  # noqa: BLE001
                    continue

                ts = _msg_timestamp(msg)
                if ts is not None and ts < min_ts:
                    continue

                subj = _decode_hdr(msg.get("Subject"))
                body = _extract_body(msg)
                code = _extract_code(subj, body)
                if not code:
                    continue

                if _matches_target(msg, target_low, body.lower()):
                    return code
                if fallback_code is None and (ts is not None and ts >= since_ts - 30.0):
                    # Only accept non-target-matched email as fallback if it clearly looks like a verification code
                    if _KEYWORD_CODE_RE.search(f"{subj}\n{body}") or _CODE_BEFORE_KW_RE.search(f"{subj}\n{body}"):
                        fallback_code = code

            if fallback_code:
                return fallback_code
        return None
    except Exception:  # noqa: BLE001
        return None
    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:  # noqa: BLE001
                pass


async def test_connection(gmail_address: str, app_password: str) -> tuple[bool, str]:
    return await asyncio.to_thread(_test_connection_sync, gmail_address, app_password)


async def fetch_otp_code(
    gmail_address: str,
    app_password: str,
    target_email: str,
    *,
    since_ts: float,
    timeout_seconds: int = 45,
    poll_interval: float = 3.0,
) -> str | None:
    """Poll Gmail inbox for up to `timeout_seconds` for a verification code sent to `target_email`."""
    deadline = time.monotonic() + max(5, int(timeout_seconds))
    # Short initial pause so the site finishes sending the email
    await asyncio.sleep(3.0)
    while True:
        code = await asyncio.to_thread(_search_once_sync, gmail_address, app_password, target_email, since_ts)
        if code:
            return code
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(poll_interval)
