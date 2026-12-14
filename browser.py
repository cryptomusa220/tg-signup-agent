"""Everything that touches Chromium through Playwright.

Each sign up gets a brand new browser with an empty profile (no cookies,
no history, no saved logins), optionally behind a proxy, and it is closed
when the job ends.
"""
import asyncio
import json
import re
from urllib.parse import urlsplit

from playwright.async_api import Browser, Page, Playwright

VIEWPORT = {"width": 1280, "height": 900}
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------- proxies

def parse_proxy(raw: str) -> dict:
    """Accepts scheme://user:pass@host:port, host:port, or host:port:user:pass."""
    raw = raw.strip()
    if not raw:
        raise ValueError("Empty proxy")
    if "://" not in raw:
        parts = raw.split(":")
        if len(parts) == 2:
            raw = f"http://{parts[0]}:{parts[1]}"
        elif len(parts) == 4:
            raw = f"http://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
        else:
            raise ValueError("Unrecognized format")
    u = urlsplit(raw)
    if u.scheme not in ("http", "https", "socks5", "socks4"):
        raise ValueError("Only http, https, socks5 and socks4 are supported")
    if not u.hostname or not u.port:
        raise ValueError("Both host and port are required")
    proxy = {"server": f"{u.scheme}://{u.hostname}:{u.port}"}
    if u.username:
        if u.scheme.startswith("socks"):
            raise ValueError("Chrome does not support SOCKS proxies with a username/password. Use an HTTP proxy instead")
        proxy["username"] = u.username
        proxy["password"] = u.password or ""
    return proxy


def mask_proxy(raw: str) -> str:
    try:
        p = parse_proxy(raw)
    except ValueError:
        return raw
    user = f"{p['username']}:****@" if p.get("username") else ""
    scheme, hostport = p["server"].split("://", 1)
    return f"{scheme}://{user}{hostport}"


# ---------------------------------------------------------------- launch

async def launch(pw: Playwright, proxy: dict | None, headless: bool = True) -> Browser:
    kwargs = {
        "headless": headless,
        "args": ["--disable-blink-features=AutomationControlled", "--no-first-run"],
    }
    if proxy:
        kwargs["proxy"] = proxy
    return await pw.chromium.launch(**kwargs)


async def new_page(browser: Browser) -> Page:
    ctx = await browser.new_context(
        viewport=VIEWPORT, user_agent=USER_AGENT, locale="en-US"
    )
    page = await ctx.new_page()
    page.set_default_timeout(15000)
    return page


async def check_ip(pw: Playwright, proxy: dict | None, headless: bool = True) -> dict:
    """Which IP do websites see? Returns ipinfo-style dict."""
    browser = await launch(pw, proxy, headless)
    try:
        page = await new_page(browser)
        for url in ("https://ipinfo.io/json", "https://api.ipify.org?format=json"):
            try:
                resp = await page.goto(url, timeout=25000)
                if resp and resp.ok:
                    return json.loads(await page.inner_text("body"))
            except Exception:  # noqa: BLE001 - try the next service
                continue
        raise RuntimeError("Could not reach the IP lookup service")
    finally:
        await browser.close()


# ---------------------------------------------------------------- page snapshot

_SNAPSHOT_JS = r"""
() => {
  document.querySelectorAll('[data-agent-id]').forEach(e => e.removeAttribute('data-agent-id'));
  const sel = 'input,textarea,select,button,a[href],[role=button],[role=link],[role=checkbox],' +
              '[role=tab],[role=option],[role=menuitem],[role=combobox],[contenteditable=true],label,summary';
  const out = [];
  let n = 0;
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return r.width > 1 && r.height > 1 && st.visibility !== 'hidden' && st.display !== 'none';
  };
  for (const el of document.querySelectorAll(sel)) {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && type === 'hidden') continue;
    if (tag === 'label') {
      const c = el.control;
      if (!c || !['checkbox', 'radio'].includes(c.type)) continue;
    }
    if (!vis(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.bottom < -50 || r.top > window.innerHeight * 2.5) continue;
    n += 1;
    if (n > 160) break;
    el.setAttribute('data-agent-id', String(n));
    let label = '';
    if (el.id) {
      const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (l) label = l.innerText.trim().replace(/\s+/g, ' ').slice(0, 60);
    }
    const isField = ['input', 'textarea', 'select'].includes(tag);
    let text = isField ? '' : (el.innerText || el.getAttribute('value') || '').trim().replace(/\s+/g, ' ').slice(0, 80);
    let value = '';
    if (isField && !['checkbox', 'radio', 'submit', 'button'].includes(type)) value = type === 'password' ? (el.value ? '***' : '') : (el.value || '').slice(0, 40);
    out.push({
      id: n, tag, type,
      name: el.getAttribute('name') || '',
      elid: el.id || '',
      placeholder: el.getAttribute('placeholder') || '',
      aria: el.getAttribute('aria-label') || '',
      role: el.getAttribute('role') || '',
      autocomplete: el.getAttribute('autocomplete') || '',
      maxlength: el.getAttribute('maxlength') || '',
      label, text, value,
      checked: el.checked === true,
      disabled: !!el.disabled,
      in_view: r.top >= 0 && r.bottom <= window.innerHeight,
    });
  }
  const bodyText = (document.body ? document.body.innerText : '').replace(/\s+\n/g, '\n').slice(0, 1800);
  return {elements: out, text: bodyText};
}
"""


async def snapshot(page: Page) -> dict:
    try:
        snap = await page.evaluate(_SNAPSHOT_JS)
    except Exception:  # noqa: BLE001 - page may be mid-navigation
        await asyncio.sleep(1.5)
        snap = await page.evaluate(_SNAPSHOT_JS)
    snap["url"] = page.url
    try:
        snap["title"] = await page.title()
    except Exception:  # noqa: BLE001
        snap["title"] = ""
    return snap


def element_line(e: dict) -> str:
    bits = [f"[{e['id']}] <{e['tag']}"]
    if e["type"]:
        bits.append(f" type={e['type']}")
    if e["role"]:
        bits.append(f" role={e['role']}")
    bits.append(">")
    for key in ("name", "placeholder", "aria", "label", "autocomplete"):
        if e.get(key):
            bits.append(f' {key}="{e[key]}"')
    if e.get("maxlength"):
        bits.append(f" maxlength={e['maxlength']}")
    if e.get("text"):
        bits.append(f' text="{e["text"]}"')
    if e.get("value"):
        bits.append(f' value="{e["value"]}"')
    if e.get("checked"):
        bits.append(" CHECKED")
    if e.get("disabled"):
        bits.append(" DISABLED")
    if not e.get("in_view"):
        bits.append(" (below, scroll)")
    return "".join(bits)


# ---------------------------------------------------------------- stable locators for recipes

_GENERATED_ID = re.compile(r"(\d{3,}|:|^[a-f0-9]{8,}$|^radix|^headlessui|^react|^mui)", re.I)


def locator_spec(e: dict) -> dict:
    """A description that can find the same element on a later visit."""
    tag = e["tag"]
    if e.get("elid") and not _GENERATED_ID.search(e["elid"]) and len(e["elid"]) < 40:
        return {"css": f'[id="{e["elid"]}"]'}
    if e.get("name") and tag in ("input", "textarea", "select", "button"):
        return {"css": f'{tag}[name="{e["name"]}"]'}
    if e.get("placeholder"):
        return {"css": f'{tag}[placeholder="{e["placeholder"]}"]'}
    if e.get("aria"):
        return {"css": f'{tag}[aria-label="{e["aria"]}"]'}
    if tag == "input" and e.get("type") in ("email", "password", "tel"):
        return {"css": f'input[type="{e["type"]}"]'}
    if tag == "input" and e.get("autocomplete") == "one-time-code":
        return {"css": 'input[autocomplete="one-time-code"]'}
    if e.get("text"):
        return {"tag": tag, "text": e["text"]}
    return {"css": tag}


async def resolve(page: Page, spec: dict, timeout: int = 10000):
    if "css" in spec:
        loc = page.locator(spec["css"]).first
    else:
        loc = page.locator(spec["tag"]).filter(
            has_text=re.compile(rf"^\s*{re.escape(spec['text'])}\s*$")
        ).first
    await loc.wait_for(state="visible", timeout=timeout)
    return loc


def by_agent_id(page: Page, agent_id):
    return page.locator(f'[data-agent-id="{int(agent_id)}"]').first


# ---------------------------------------------------------------- actions

async def open_url(page: Page, url: str):
    """Open a URL without waiting for every slow script/ad on heavy sites.

    Only fails if the site sends nothing at all within 60 seconds.
    """
    try:
        await page.goto(url, wait_until="commit", timeout=60000)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            "The site did not respond within 60 seconds. Check the link, your internet connection and the proxy."
        ) from e
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=30000)
    except Exception:  # noqa: BLE001 - slow page: carry on with what has loaded
        pass
    await asyncio.sleep(3)


async def settle(page: Page):
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception:  # noqa: BLE001
        pass
    await asyncio.sleep(1.5)


async def do_action(page: Page, action: str, loc=None, value: str = "", seconds: float = 0):
    """Run one action. loc is a Playwright locator for element actions."""
    if action == "click":
        try:
            await loc.click(timeout=8000)
        except Exception:  # noqa: BLE001 - covered by overlay etc.
            await loc.click(timeout=5000, force=True)
    elif action == "fill":
        try:
            await loc.fill(value, timeout=8000)
        except Exception:  # noqa: BLE001 - custom input widgets
            await loc.click(timeout=5000)
            await page.keyboard.press("Control+A")
            await page.keyboard.type(value, delay=40)
    elif action == "type":
        # Click then type key by key: works for OTP boxes that jump forward.
        await loc.click(timeout=8000)
        await page.keyboard.type(value, delay=90)
    elif action == "select":
        try:
            await loc.select_option(label=value, timeout=8000)
        except Exception:  # noqa: BLE001
            await loc.select_option(value=value, timeout=8000)
    elif action == "check":
        try:
            await loc.check(timeout=8000)
        except Exception:  # noqa: BLE001 - styled checkbox
            await loc.click(timeout=5000, force=True)
    elif action == "press":
        await page.keyboard.press(value or "Enter")
    elif action == "scroll":
        await page.mouse.wheel(0, 700)
    elif action == "goto":
        await open_url(page, value)
    elif action == "wait":
        await asyncio.sleep(max(1.0, min(float(seconds or 3), 20.0)))
        return
    else:
        raise ValueError(f"unknown action {action}")
    await settle(page)
