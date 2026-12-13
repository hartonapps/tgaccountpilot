# TG Account Pilot

TG Account Pilot — by happiness (`@emxworld`). This is the new root-level bot. The existing `cypherus/` folder is not used or modified.

## Setup

```bash
python -m venv .venv
.venv\\Scripts\\activate       # Windows
pip install -r requirements.txt
```

Website screenshots use the lightweight `image.thum.io` rendering endpoint through the existing `httpx` dependency. No Chrome, Edge, browser driver, shell command, or extra system package is required on the host. The Download control uses `yt-dlp`, limits videos to 15 minutes, shows download progress, and can send the completed media as a fresh upload through the connected user account.

Put the BotFather token in `.env`:

```env
BOT_TOKEN=123456:replace_me
```

Edit `config.py` to set `OFFICIAL_GROUP_USERNAME`, `OFFICIAL_CHANNEL_USERNAME`, and optional `WELCOME_IMAGE_URL`. Each connected account joins the configured public group/channel on connection and startup, then receives a pinned control-panel message in the bot chat.

Set `CONTROL_OWNER_ID` to the owner's numeric Telegram user ID. This prevents anyone else from starting the control bot or adding an account. If it is left at `0`, an already-connected account owner is used; for a new deployment, set it before the first login.

Start it with:

```bash
python bot.py
```

Open the bot in Telegram and press **Connect Telegram account**. The bot collects API ID, API hash, phone number, Telegram login code, and 2FA password through the private chat. Send the login code exactly as Telegram displays it, including spaces. The **Ping** button measures the connected account and sends the result to this bot chat; **Runtime** shows bot uptime.

Connected account sessions and API details are stored in `.env` so they survive restarts. Each bot user can connect exactly one Telegram account. Keep `.env` private and never commit it.

The bot control panel currently controls `vvwatch`, `anti-delete`, `anti-edit`, `help`, `ping`, `runtime`, Screenshot, Download, and QR Code. Pause/resume and confirmed account deletion are grouped under **Settings**. Feature controls update immediately without restarting. Each feature has excluded-user management, including a list and remove/add-back actions. Settings also provides media-cache chat exclusions so media from busy chats is not downloaded; cached files are cleaned after 24 hours.

The connected userbot remains active while the process runs; feature output is sent only to the bot chat. A fresh welcome message containing the control-bot link is sent to Saved Messages on every bot startup; if `WELCOME_IMAGE_URL` is set, it includes that image. Account activity logging to `activity_log.json` is disabled.

The connected account can be paused/resumed or deleted from the same control panel. Deletion requires confirmation and removes its saved session from `.env`; a paused account has no active feature handlers and cannot be pinged until resumed.
