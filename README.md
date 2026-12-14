# Telegram Sign Up Agent

Send a website link and an email address to your Telegram bot. A hidden, fresh browser on your PC opens the site, and Gemini AI reads each page and completes the sign up. When a verification code is needed, the bot asks you for it in Telegram and sends a screenshot when finished.

Architecture and design decisions: [PLAN.md](PLAN.md)

---

## Installation (Windows, one time)

### 1. Requirements
- **Python 3.12** from python.org. During installation, tick **"Add python.exe to PATH"**.
- **Git for Windows**. In Command Prompt: `winget install --id Git.Git -e --source winget`
  (Close and reopen Command Prompt after installing.)

### 2. Download the bot
Open **Command Prompt** and run:
```
cd C:\
git clone https://github.com/cryptomusa220/tg-signup-agent signup-bot
cd signup-bot
setup.bat
```
`setup.bat` creates a virtual environment, installs the packages and downloads Chromium. When it finishes, the `.env` file opens in Notepad.

### 3. Create the Telegram bot
1. In Telegram, open **@BotFather**, send `/newbot` and follow the steps.
2. Copy the token and paste it into `.env`:
   ```
   BOT_TOKEN=123456:ABC...
   ```

### 4. Authorize your account
1. Run `start.bat` and send `/start` to your bot. It replies with your Telegram ID.
2. Add it to `.env`, then restart the bot:
   ```
   ALLOWED_USER_IDS=123456789
   ```
   Only the IDs listed here can use the bot.

### 5. Run in the background
| Script | Purpose |
|---|---|
| `start.bat` | Run in a visible window (for testing) |
| `autostart_on.bat` | Start hidden now and on every Windows start |
| `autostart_off.bat` | Remove the auto start |
| `stop.bat` | Stop the bot |

Logs are written to `data\bot.log`.

---

## First use in Telegram
1. Send `/menu`.
2. **🔑 Gemini API Key**: send your key (free at aistudio.google.com/apikey). The message is deleted after saving.
3. **🤖 Models → 📋 Model List**: tap 📋 next to a model to copy its name, then tap **⭐ Set Main Model** and paste it. Optionally set a **🛟 Backup** model, used automatically when the main model hits its rate limit.
4. **🚀 New Sign Up**: send the link, the email, then the profile details in this format (or tap **♻️ Use last details**):
   ```
   First name: John
   Last name: Smith
   Date of birth: 15/08/1998
   Password: MyPass@2025
   ```
   Password is optional. Optionally add instructions or a reference screenshot, then tap **▶️ Start**.

## Site Guides
Use **📝 Site Guides** to tell the AI the exact steps for a site, so it goes straight through:
```
example.com
1. Enter the email and click Continue.
2. Enter the verification code (the page continues automatically).
3. Enter first name, last name and date of birth, then click Continue.
```
After the first successful sign up, the steps are also saved as a recipe and replayed without AI.

## Saved Accounts
Every successful sign up is recorded (site, email, name, date of birth, time). **📁 Saved Accounts → 📄 Download Accounts File** (or `/accounts`) sends them as a text file.

## Clean chat
Only the current menu stays on screen. Notices (confirmations, errors, "Received") are deleted after 5 seconds, test results after 15 seconds, and input prompts as soon as you answer. **Sign up results are never deleted.** Change the delay with `AUTO_DELETE_SECONDS` in `.env` (0 keeps everything).

## Proxies
Use **🌐 Proxy / IP** to add, test, activate and remove proxies. If the active proxy fails, the bot does not fall back to your direct connection; it stops and reports the problem.

- **Add Proxies**: paste many at once, one per line.
- **🧪 Test All**: checks every proxy now and deletes the ones with no connection.
- **🔁 Auto Switch**: with it on, a sign up always runs through a working proxy, even if none is selected. Before each sign up the active proxy is checked; dead ones are deleted and the next working one becomes active. It reacts only to connection failures, never to a website refusing a sign up. If no proxy works, the sign up is not started (it never falls back to your home connection).
- **Hourly health check**: every hour the bot tests all proxies and deletes dead ones automatically, then tells you what was removed.
- Each sign up shows which connection it uses, e.g. `🌐 Using proxy 2: IP 54.39.158.138 (France)`.
- Large lists: `/useproxy 7`, `/testproxy 7`, `/delproxy 7`.

Supported formats: `http://user:pass@1.2.3.4:8080`, `1.2.3.4:8080:user:pass`, `1.2.3.4:8080`, `socks5://1.2.3.4:1080` (SOCKS without authentication only).

## Updating
```
cd C:\signup-bot
git pull
```
Your `.env` file and `data` folder (settings and recipes) are never touched by updates. Restart the bot afterwards (`stop.bat`, then `autostart_on.bat` or `start.bat`).

## Limitations
- CAPTCHA or human verification: the bot stops and sends a screenshot. It does not attempt to solve or bypass them.
- Sites that only allow Google/Apple sign in.
- Forms embedded from another site inside an iframe.
