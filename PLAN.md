# Design and Architecture

## Goal
Create accounts on any website from a phone, through Telegram, without opening a browser. Instead of writing custom code for each site, an AI model reads each page and decides what to do.

## Key decisions
| Area | Decision |
|---|---|
| Hosting | Windows PC first. Later a VPS or Railway; the code is the same, only `.env` changes |
| Browser | Playwright Chromium, headless. A fresh, empty profile for every sign up, closed when finished |
| AI | Gemini API, with a main and a backup model selectable from the Telegram menu |
| Network | Direct connection by default. Proxies can be added, tested, activated and disabled from the menu |
| Security | Only IDs in `ALLOWED_USER_IDS` can use the bot. Messages containing API keys, proxies, passwords and codes are deleted by the bot |
| CAPTCHA | Never solved or bypassed. The bot stops and sends a screenshot |

## How it works
```
Phone (Telegram) <-> Telegram servers <-> bot.py on the PC
                                             |
                                             +- agent.py   AI loop: observe page -> ask Gemini -> act -> repeat
                                             +- browser.py Chromium control (with or without proxy)
                                             +- gemini.py  model list, JSON responses
```

1. The bot long-polls Telegram for new messages, so no public IP or open port is needed.
2. A sign up launches a new Chromium instance and opens the link.
3. On each step, the visible interactive elements (numbered), a page text excerpt and a screenshot are sent to Gemini.
4. Gemini returns a batch of actions for the whole page (fill every field, then click Continue), e.g. `{"action": "fill", "id": 4, "value": "{{email}}"}`. Typed values are verified, dropdowns (native and custom) are matched by text, and the bot reports when a click did not change the page. The AI never writes the real email, password or code; it uses `{{...}}` placeholders that the program fills in, asking the user in Telegram when a value is unknown.
5. When the site sends a verification code, the AI requests it (`ask_user`), the bot asks you, and the sign up continues from the same page.
6. When the account is created, the AI returns `done` and the final screenshot is sent.

## Recipes
After a successful sign up, the steps are saved to `data/recipes/<site>.json`. The next sign up on the same site replays them without AI and makes a single AI call at the end to confirm success. If a step no longer matches, the AI continues from there. Recipes can be removed or disabled from the menu.

## Files
| File | Purpose |
|---|---|
| `bot.py` | Telegram menus, buttons, settings, running sign ups |
| `agent.py` | AI loop, recipe saving and replay |
| `browser.py` | Chromium launch, page snapshot, actions, proxy parsing, IP check |
| `gemini.py` | Gemini REST client: model list, model guidance, JSON responses |
| `store.py` | Reading and writing `data/settings.json`, recipes and site guides |
| `userdata.py` | Profile fields, date of birth parsing and the `{{dob_*}}` placeholders |
| `setup.bat`, `start.bat`, `start_hidden.vbs`, `stop.bat`, `autostart_on.bat`, `autostart_off.bat` | Windows install, start, stop, auto start |

## Telegram menu
- 🚀 New Sign Up: link → email → optional instructions/screenshot → Start. Sending a link directly also starts one.
- 🔑 Gemini API Key: set, change, remove. The key is verified when saved.
- 🤖 Models: every model available to the key, with guidance on when to use each and one-tap 📋 copy buttons. Set main/backup, test.
- 🌐 Proxy / IP: add, list, activate, test (shows IP, location and provider), remove, disable.
- 📚 Recipes: list, remove, enable/disable.
- 📝 Site Guides: per-site step instructions for the AI (built-in ones in `site_guides.json`, yours override them).
- 📊 Status, ❓ Help. Commands: /menu /signup /cancel /models /proxy /status /myid

## Possible next steps
- Dockerfile for VPS/Railway
- Several sign ups in parallel
- Support for forms inside iframes
