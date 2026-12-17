from __future__ import annotations

import asyncio
from io import BytesIO
import json
import logging
import os
import re
import time
from datetime import datetime, timezone, timedelta
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx
from dotenv import dotenv_values
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.error import BadRequest, NetworkError, TimedOut
from telethon import TelegramClient, errors, events, functions, types
from telethon.sessions import StringSession

from config import (
    APP_NAME,
    APP_SIGNATURE,
    CONTROL_OWNER_ID,
    OFFICIAL_CHANNEL_USERNAME,
    OFFICIAL_GROUP_USERNAME,
    WELCOME_IMAGE_URL,
)

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
ACTIVITY_LOG = ROOT / "activity_log.json"
logger = logging.getLogger(APP_NAME.lower().replace(" ", "-"))
START_TIME = time.monotonic()
MEDIA_CACHE_TTL_SECONDS = 24 * 60 * 60

SCREENSHOT_DEVICE_WIDTHS = {"phone": 430, "tablet": 820, "laptop": 1366}


@dataclass
class LoginFlow:
    api_id: int | None = None
    api_hash: str = ""
    phone: str = ""
    phone_code_hash: str = ""
    client: TelegramClient | None = None
    step: str = "api_id"


def load_accounts() -> list[dict]:
    raw = dotenv_values(ENV_FILE).get("CONNECTED_ACCOUNTS_JSON", "[]") or "[]"
    try:
        accounts = json.loads(raw)
        if not isinstance(accounts, list):
            return []
        unique: list[dict] = []
        owners: set[int] = set()
        for account in accounts:
            owner_id = account.get("owner_id")
            if owner_id in owners:
                continue
            owners.add(owner_id)
            unique.append(account)
        return unique
    except json.JSONDecodeError:
        logger.warning("CONNECTED_ACCOUNTS_JSON is invalid; starting with no accounts")
        return []


def get_account(owner_id: int) -> dict | None:
    return next((item for item in load_accounts() if item.get("owner_id") == owner_id), None)


def record_action(action: str, user_id: int | None = None, **details: object) -> None:
    """Compatibility hook; account activity logging is disabled."""
    return


def is_control_owner(user_id: int) -> bool:
    """Only the configured owner may use this bot or add an account."""
    if CONTROL_OWNER_ID:
        return int(CONTROL_OWNER_ID) == int(user_id)
    saved_owner = dotenv_values(ENV_FILE).get("CONTROL_OWNER_ID", "")
    if saved_owner and str(saved_owner).isdigit():
        return int(saved_owner) == int(user_id)
    return any(int(account.get("owner_id", 0)) == int(user_id) for account in load_accounts())


def save_env_value(key: str, value: str) -> None:
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    rendered = value.replace("\\", "\\\\").replace('"', '\\"')
    replacement = f'{key}="{rendered}"'
    found = False
    output: list[str] = []
    for line in lines:
        if line.strip().startswith(f"{key}="):
            output.append(replacement)
            found = True
        else:
            output.append(line)
    if not found:
        output.append(replacement)
    ENV_FILE.write_text("\n".join(output).rstrip() + "\n", encoding="utf-8")


def persist_accounts(accounts: list[dict]) -> None:
    save_env_value("CONNECTED_ACCOUNTS_JSON", json.dumps(accounts, separators=(",", ":")))


def main_menu(account: dict | None = None) -> InlineKeyboardMarkup:
    if not account:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Connect Telegram account", callback_data="connect")],
            [InlineKeyboardButton("🏠 Main menu", callback_data="main")],
        ])
    settings = account_settings(account)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👁 vvwatch", callback_data="feature:vvwatch")],
        [InlineKeyboardButton("🗑 anti-delete", callback_data="feature:anti_delete")],
        [InlineKeyboardButton("✏️ anti-edit", callback_data="feature:anti_edit")],
        [InlineKeyboardButton("❔ Help", callback_data="help")],
        [InlineKeyboardButton("📡 Ping", callback_data="ping")],
        [InlineKeyboardButton("⏱ Runtime", callback_data="runtime")],
        [InlineKeyboardButton(
            "▶️ Resume account" if settings.get("paused") else "⏸ Pause account",
            callback_data="resume" if settings.get("paused") else "pause",
        )],
        [InlineKeyboardButton("🗑 Delete account", callback_data="delete")],
        [InlineKeyboardButton("🏠 Main menu", callback_data="main")],
    ])


def format_runtime(seconds: float) -> str:
    total = max(0, int(seconds))
    days, total = divmod(total, 86400)
    hours, total = divmod(total, 3600)
    minutes, secs = divmod(total, 60)
    return f"{days}d {hours}h {minutes}m {secs}s"


def account_settings(account: dict) -> dict:
    settings = account.setdefault("settings", {})
    settings.setdefault("vvwatch", False)
    settings.setdefault("anti_delete", False)
    settings.setdefault("anti_edit", False)
    settings.setdefault("paused", False)
    return settings


def account_key(account: dict) -> str:
    return f"{account.get('owner_id')}:{account.get('telegram_user_id')}"


async def send_account_output(
    application: Application,
    account: dict,
    text: str,
    document=None,
) -> bool:
    """Deliver extracted account output only to the control bot chat."""
    chat_id = account.get("owner_id")
    event_details = account.pop("_event_sender_details", "")
    custom_caption = account.pop("_event_caption", "")
    document = document or account.pop("_event_document", None)
    cleanup = account.pop("_event_cleanup", None)
    if custom_caption:
        text = custom_caption
    elif event_details:
        text = f"{event_details}\n{text}"
    delivered = False
    for attempt in range(3):
        try:
            if document is not None:
                await application.bot.send_document(
                    chat_id=chat_id,
                    document=document,
                    caption=text,
                )
            else:
                await application.bot.send_message(chat_id=chat_id, text=text)
            delivered = True
            break
        except (NetworkError, TimedOut) as exc:
            if attempt == 2:
                record_action("bot_output_failed", account.get("owner_id"), error=exc.__class__.__name__)
            else:
                await asyncio.sleep(1)
        except Exception as exc:
            record_action("bot_output_failed", account.get("owner_id"), error=exc.__class__.__name__)
            break
    if delivered and cleanup:
        cleanup()
    return delivered


async def send_control_setup(application: Application, client: TelegramClient, account: dict) -> None:
    chat_id = account.get("owner_id")
    bot_user = await application.bot.get_me()
    bot_link = f"https://t.me/{bot_user.username}" if bot_user.username else "Open the control bot chat"
    caption = f"{APP_NAME}\n{APP_SIGNATURE}\n\nAccount control panel:\n{bot_link}"
    welcome_image = None
    if WELCOME_IMAGE_URL.strip():
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=True) as http:
                response = await http.get(WELCOME_IMAGE_URL.strip())
                response.raise_for_status()
                from PIL import Image
                image = Image.open(BytesIO(response.content)).convert("RGB")
                converted = BytesIO()
                converted.name = "tg_account_pilot_welcome.jpg"
                image.save(converted, format="JPEG", quality=90)
                converted.seek(0)
                welcome_image = converted
        except Exception as exc:
            logger.info("Could not prepare welcome image: %s", exc)
    try:
        try:
            if welcome_image is not None:
                welcome_image.seek(0)
                await client.send_file("me", welcome_image, caption=caption, force_document=False)
            else:
                await client.send_message("me", caption)
            record_action("saved_messages_panel_sent", account.get("owner_id"), telegram_user_id=account.get("telegram_user_id"))
        except Exception as exc:
            record_action("saved_messages_panel_failed", account.get("owner_id"), error=exc.__class__.__name__)
        if welcome_image is not None:
            welcome_image.seek(0)
            message = await application.bot.send_photo(
                chat_id=chat_id,
                photo=welcome_image,
                caption=caption,
                reply_markup=main_menu(account),
            )
        else:
            message = await application.bot.send_message(chat_id=chat_id, text=caption, reply_markup=main_menu(account))
        try:
            await application.bot.pin_chat_message(chat_id=chat_id, message_id=message.message_id, disable_notification=True)
        except Exception:
            pass
        record_action("control_panel_sent", account.get("owner_id"), telegram_user_id=account.get("telegram_user_id"))
    except Exception as exc:
        record_action("control_panel_send_failed", account.get("owner_id"), error=exc.__class__.__name__)


def save_account_settings(account: dict, **changes: bool) -> None:
    accounts = load_accounts()
    for item in accounts:
        if account_key(item) == account_key(account):
            account_settings(item).update(changes)
            account["settings"] = item["settings"]
            persist_accounts(accounts)
            return


def normalize_target(value: str) -> str:
    return (value or "").strip().replace("https://t.me/", "").lstrip("@").rstrip("/")


async def join_configured_chats(client: TelegramClient, account: dict) -> None:
    for kind, target in (("group", OFFICIAL_GROUP_USERNAME), ("channel", OFFICIAL_CHANNEL_USERNAME)):
        target = (target or "").strip()
        if not target:
            continue
        try:
            if "+" in target or "joinchat/" in target:
                invite_hash = target.split("+")[-1].split("/")[-1].split("?")[0]
                await client(functions.messages.ImportChatInviteRequest(hash=invite_hash))
            else:
                await client(functions.channels.JoinChannelRequest(channel=normalize_target(target)))
            record_action("joined_configured_chat", account.get("owner_id"), kind=kind, target=normalize_target(target))
        except errors.UserAlreadyParticipantError:
            record_action("configured_chat_already_joined", account.get("owner_id"), kind=kind, target=normalize_target(target))
        except Exception as exc:
            logger.info("Could not join %s %s: %s", kind, target, exc)
            record_action("configured_chat_join_failed", account.get("owner_id"), kind=kind, error=exc.__class__.__name__)


def control_feature_text(feature: str, enabled: bool) -> str:
    details = {
        "vvwatch": "Watches incoming view-once or expiring media and sends a copy here.",
        "anti_delete": "Sends cached incoming message details here when a message is deleted.",
        "anti_edit": "Sends the old and new message text here when an incoming message is edited.",
    }
    return f"{feature.replace('_', '-')}\n\n{details[feature]}\n\nStatus: {'ON' if enabled else 'OFF'}"


def control_feature_buttons(feature: str, enabled: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"{'✅' if enabled else '⬜'} On", callback_data=f"feature_set:{feature}:on"),
            InlineKeyboardButton(f"{'✅' if not enabled else '⬜'} Off", callback_data=f"feature_set:{feature}:off"),
        ],
        [InlineKeyboardButton("🏠 Main menu", callback_data="main")],
    ])


def control_help_buttons() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👁 vvwatch", callback_data="help:vvwatch")],
        [InlineKeyboardButton("🗑 anti-delete", callback_data="help:anti_delete")],
        [InlineKeyboardButton("✏️ anti-edit", callback_data="help:anti_edit")],
        [InlineKeyboardButton("❔ help", callback_data="help:help")],
        [InlineKeyboardButton("🏠 Main menu", callback_data="main")],
    ])


def control_help_text(feature: str | None = None) -> str:
    details = {
        "vvwatch": "👁 vvwatch\nSends incoming view-once or expiring media to this control chat.\n\nUse the On/Off buttons.",
        "anti_delete": "🗑 anti-delete\nSends deleted incoming message details to this control chat.\n\nUse the On/Off buttons.",
        "anti_edit": "✏️ anti-edit\nSends the old and new text when an incoming message is edited.\n\nUse the On/Off buttons.",
        "help": "❔ help\nShows the available account commands.",
    }
    return details[feature] if feature else f"{APP_NAME} commands\n\nSelect a command."


def control_account_text(account: dict) -> str:
    settings = account_settings(account)
    name = account.get("name") or account.get("username") or account.get("phone", "account")
    return f"{APP_NAME}\n{APP_SIGNATURE}\n\nAccount: {name}\nStatus: {'PAUSED' if settings.get('paused') else 'ACTIVE'}"


def is_expiring_or_view_once(message) -> bool:
    """Recognize Telegram's view-once/TTL flags across media variants."""
    if getattr(message, "ttl_period", None) is not None:
        return True
    media = getattr(message, "media", None)
    if not media:
        return False
    if getattr(media, "ttl_seconds", None) is not None:
        return True
    for nested in (getattr(media, "photo", None), getattr(media, "document", None)):
        if getattr(nested, "ttl_seconds", None) is not None:
            return True
    return False


async def cleanup_media_cache(account: dict) -> None:
    cache_root = ROOT / "account_media" / str(account.get("telegram_user_id")) / "deleted_cache"
    while True:
        try:
            cutoff = time.time() - MEDIA_CACHE_TTL_SECONDS
            if cache_root.exists():
                for path in cache_root.rglob("*"):
                    if path.is_file() and path.stat().st_mtime < cutoff:
                        path.unlink(missing_ok=True)
        except Exception as exc:
            record_action("anti_delete_cache_cleanup_failed", account.get("owner_id"), error=exc.__class__.__name__)
        await asyncio.sleep(3600)


def clear_media_cache_files(account: dict) -> tuple[int, int]:
    """Delete only cached deleted-media files for one connected account."""
    cache_root = ROOT / "account_media" / str(account.get("telegram_user_id")) / "deleted_cache"
    files = 0
    bytes_cleared = 0
    if not cache_root.exists():
        return files, bytes_cleared
    for path in sorted(cache_root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if path.is_file():
            try:
                bytes_cleared += path.stat().st_size
                path.unlink()
                files += 1
            except OSError:
                pass
        elif path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass
    return files, bytes_cleared


def normalize_screenshot_url(value: str) -> str | None:
    value = (value or "").strip()
    if not re.match(r"^https?://", value, re.IGNORECASE):
        value = "https://" + value
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return value


async def fetch_website_screenshot(url: str, device: str) -> bytes:
    """Fetch a rendered screenshot without installing or running a browser."""
    width = SCREENSHOT_DEVICE_WIDTHS[device]
    encoded_url = quote(url, safe="")
    screenshot_url = f"https://image.thum.io/get/noanimate/wait/3/viewportWidth/{width}/width/{width}/?url={encoded_url}"
    async with httpx.AsyncClient(timeout=45, follow_redirects=True) as client:
        response = await client.get(screenshot_url)
        response.raise_for_status()
        return response.content


def download_with_ytdlp(url: str, output_dir: str, progress: dict) -> str:
    """Download one media item, rejecting videos longer than 15 minutes."""
    import yt_dlp

    Path(output_dir).mkdir(parents=True, exist_ok=True)

    def progress_hook(data: dict) -> None:
        status = data.get("status")
        if status == "downloading":
            progress.update({
                "status": "downloading",
                "percent": data.get("_percent_str", "0%"),
                "speed": data.get("_speed_str", "-"),
                "eta": data.get("_eta_str", "-"),
            })
        elif status == "finished":
            progress.update({"status": "processing", "percent": "100%", "speed": "-", "eta": "-"})

    def duration_filter(info: dict, *, incomplete: bool = False):
        duration = info.get("duration")
        if duration is not None and duration > 15 * 60:
            return "Videos longer than 15 minutes are not supported."
        return None

    options = {
        "format": "best[height<=720][ext=mp4]/best[height<=720]/best",
        "outtmpl": str(Path(output_dir) / "%(title).80s [%(id)s].%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": True,
        "merge_output_format": "mp4",
        "progress_hooks": [progress_hook],
        "match_filter": duration_filter,
    }
    with yt_dlp.YoutubeDL(options) as downloader:
        info = downloader.extract_info(url, download=True)
        selected = downloader.prepare_filename(info)
        path = Path(selected)
        if not path.exists():
            candidates = sorted(Path(output_dir).glob("*"), key=lambda item: item.stat().st_mtime, reverse=True)
            if not candidates:
                raise FileNotFoundError("Download completed without an output file.")
            path = candidates[0]
    progress["status"] = "finished"
    return str(path)


def make_qr_image(value: str) -> BytesIO:
    import qrcode

    image = qrcode.make(value)
    output = BytesIO()
    image.save(output, format="PNG")
    output.seek(0)
    return output


async def read_qr_image(image_bytes: bytes) -> str:
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            "https://api.qrserver.com/v1/read-qr-code/",
            files={"file": ("qr.png", image_bytes, "image/png")},
        )
        response.raise_for_status()
        payload = response.json()
    for item in payload if isinstance(payload, list) else []:
        for symbol in item.get("symbol", []):
            if symbol.get("error") is None and symbol.get("data"):
                return str(symbol["data"])
    raise ValueError("No QR code was found in that image.")


async def register_account_handlers(client: TelegramClient, account: dict, application: Application) -> None:
    account_settings(account)
    message_cache: dict[tuple[int, int], dict[str, object]] = {}
    private_cache: dict[int, dict[str, object]] = {}
    reported_deletes: dict[tuple[int, int], float] = {}
    reported_reactions: dict[tuple[int, int, str], float] = {}

    async def clear_runtime_cache() -> None:
        message_cache.clear()
        private_cache.clear()
        reported_deletes.clear()
        reported_reactions.clear()

    application.bot_data.setdefault("cache_clearers", {})[account_key(account)] = clear_runtime_cache

    async def sender_details(sender_id: int | None) -> str:
        if not sender_id:
            return "Username: unavailable\n#Unknown"
        name = str(sender_id)
        username = "unavailable"
        try:
            sender = await client.get_entity(sender_id)
            name = " ".join(filter(None, [getattr(sender, "first_name", None), getattr(sender, "last_name", None)])) or name
            username = getattr(sender, "username", None) or "unavailable"
        except Exception:
            pass
        hashtag = re.sub(r"[^A-Za-z0-9_]", "", name.replace(" ", "_")) or f"User{sender_id}"
        return f"Username: @{username}\n#{hashtag}"

    def live_account() -> dict:
        return get_account(account.get("owner_id")) or account

    async def sender_username(sender_id: int | None) -> str:
        if not sender_id:
            return ""
        try:
            sender = await client.get_entity(sender_id)
            return (getattr(sender, "username", None) or "").lower()
        except Exception:
            return ""

    def is_excluded(settings: dict, feature: str, sender_id: int | None, username: str = "", chat_id: int | None = None, chat_username: str = "") -> bool:
        excluded = {str(item).lstrip("@").lower() for item in settings.get("excluded_users", {}).get(feature, [])}
        return any(value in excluded for value in {
            str(sender_id or ""), str(username or "").lstrip("@"),
            str(chat_id or ""), str(chat_username or "").lstrip("@"),
        } if value)

    async def chat_username(chat_id: int | None) -> str:
        if chat_id is None:
            return ""
        try:
            chat = await client.get_entity(chat_id)
            return (getattr(chat, "username", None) or "").lower()
        except Exception:
            return ""

    def chat_is_excluded(settings: dict, chat_id: int | None, username: str = "") -> bool:
        # Media caching is an allowlist: no chat is cached until explicitly added.
        allowed = {str(item).lstrip("@").lower() for item in settings.get("cache_chats", [])}
        return not any(value in allowed for value in {str(chat_id or ""), str(username or "").lstrip("@")} if value)

    async def event_caption(chat_id: int | None, message_id: int, sender_id: int | None, date=None, suffix: str = "") -> str:
        chat_name = "Unknown chat"
        chat_username = None
        chat_type = "Unknown"
        if chat_id is not None:
            try:
                chat = await client.get_entity(chat_id)
                chat_name = getattr(chat, "title", None) or " ".join(filter(None, [getattr(chat, "first_name", None), getattr(chat, "last_name", None)])) or str(chat_id)
                chat_username = getattr(chat, "username", None)
                chat_type = chat.__class__.__name__
            except Exception:
                pass
        sender_name = str(sender_id or "Unknown")
        sender_username = None
        if sender_id:
            try:
                sender = await client.get_entity(sender_id)
                sender_name = " ".join(filter(None, [getattr(sender, "first_name", None), getattr(sender, "last_name", None)])) or sender_name
                sender_username = getattr(sender, "username", None)
            except Exception:
                pass
        lines = [
            "Account event",
            "",
            f"Chat: {chat_name}",
            f"Username: @{chat_username}" if chat_username else "Username: -",
            f"Chat ID: {chat_id or '-'}",
            f"Type: {chat_type}",
        ]
        if chat_username:
            lines.append(f"Link: https://t.me/{chat_username}/{message_id}")
        lines.extend([
            "",
            f"From: {sender_name}" + (f" (@{sender_username})" if sender_username else ""),
            f"From ID: {sender_id or '-'}",
            f"Date: {date or '-'}",
        ])
        if suffix:
            lines.append(suffix)
        return "\n".join(lines)

    def claim_delete(chat_id: int | None, message_id: int) -> bool:
        now = time.monotonic()
        key = (int(chat_id or 0), int(message_id))
        previous = reported_deletes.get(key)
        reported_deletes[key] = now
        for old_key, timestamp in list(reported_deletes.items()):
            if now - timestamp > 30:
                reported_deletes.pop(old_key, None)
        return previous is None or now - previous > 5

    def remove_cached_message(cached: dict[str, object], message_id: int) -> None:
        path = cached.get("media_path")
        if path:
            try:
                Path(str(path)).unlink(missing_ok=True)
            except OSError:
                pass
        chat_id = cached.get("chat_id")
        if chat_id is not None:
            message_cache.pop((int(chat_id), int(message_id)), None)
        private_cache.pop(int(message_id), None)

    def reaction_text(reaction) -> str:
        return getattr(reaction, "emoticon", None) or f"custom emoji {getattr(reaction, 'document_id', 'unknown')}"

    @client.on(events.NewMessage(incoming=True))
    async def account_message_handler(event):
        msg = event.message
        current = live_account()
        if int(event.chat_id) == int(current.get("owner_id")):
            return
        if account_settings(current).get("paused"):
            return
        settings = account_settings(current)
        username = await sender_username(event.sender_id)
        current_chat_username = await chat_username(event.chat_id)
        cached_message = {
            "text": msg.raw_text or "",
            "sender_id": event.sender_id,
            "sender_username": username,
            "chat_id": int(event.chat_id),
            "chat_username": current_chat_username,
            "message_id": int(msg.id),
            "date": str(msg.date),
        }
        media = getattr(msg, "media", None)
        is_expiring = is_expiring_or_view_once(msg)
        excluded_event = is_excluded(settings, "vvwatch", event.sender_id, username, event.chat_id, current_chat_username)
        if settings.get("vvwatch") and not excluded_event and is_expiring:
            cached_message["suppress_delete"] = True
        cache_media = media and not chat_is_excluded(settings, event.chat_id, current_chat_username)
        cache_allowed = (
            settings.get("anti_delete") and not is_excluded(settings, "anti_delete", event.sender_id, username, event.chat_id, current_chat_username)
        ) or (
            settings.get("reactions") and not is_excluded(settings, "reactions", event.sender_id, username, event.chat_id, current_chat_username)
        )
        if cache_allowed and cache_media:
            try:
                cache_dir = ROOT / "account_media" / str(account.get("telegram_user_id")) / "deleted_cache"
                cached_path = await msg.download_media(file=cache_dir)
                if cached_path:
                    cached_message["media_path"] = str(cached_path)
            except Exception as exc:
                record_action("anti_delete_media_cache_failed", current.get("owner_id"), error=exc.__class__.__name__)
        message_cache[(int(event.chat_id), int(msg.id))] = cached_message
        if event.is_private:
            private_cache[int(msg.id)] = {
                "chat_id": int(event.chat_id),
                **cached_message,
            }
        if settings.get("vvwatch") and not is_excluded(settings, "vvwatch", event.sender_id, username, event.chat_id, current_chat_username) and media and is_expiring:
            try:
                saved_path = cached_message.get("media_path") or await msg.download_media(file=ROOT / "account_media" / str(account.get("telegram_user_id")))
                if saved_path:
                    account["_event_sender_details"] = await sender_details(event.sender_id)
                    account["_event_caption"] = await event_caption(
                        int(event.chat_id), int(msg.id), event.sender_id, msg.date, "Event: view-once/expiring media"
                    )
                    await send_account_output(application, account, "👁 vvwatch saved incoming expiring media.", document=saved_path)
                    record_action("vvwatch_saved_media", account.get("owner_id"), telegram_user_id=account.get("telegram_user_id"))
            except Exception as exc:
                record_action("vvwatch_save_failed", account.get("owner_id"), error=exc.__class__.__name__)

    @client.on(events.MessageDeleted())
    async def deleted_handler(event):
        current = live_account()
        if account_settings(current).get("paused") or not account_settings(current).get("anti_delete"):
            return
        for message_id in event.deleted_ids:
            chat_id = getattr(event, "chat_id", None)
            cached = message_cache.get((int(chat_id), int(message_id))) if chat_id is not None else None
            if cached is None and chat_id is None:
                cached = next(
                    (item for (cached_chat, cached_id), item in message_cache.items() if cached_id == int(message_id)),
                    None,
                )
            if cached:
                if cached.get("suppress_delete") or is_excluded(account_settings(current), "anti_delete", cached.get("sender_id"), cached.get("sender_username", ""), cached.get("chat_id"), cached.get("chat_username", "")) or not claim_delete(cached.get("chat_id"), int(message_id)):
                    continue
                account["_event_sender_details"] = await sender_details(cached.get("sender_id"))
                account["_event_document"] = cached.get("media_path")
                account["_event_caption"] = await event_caption(
                    cached.get("chat_id"), int(cached.get("message_id", message_id)), cached.get("sender_id"), cached.get("date"),
                    f"Event: deleted message\n\nMessage:\n{cached.get('text') or '[media]'}"
                )
                account["_event_cleanup"] = lambda cached=cached, message_id=message_id: remove_cached_message(cached, int(message_id))
                await send_account_output(application, account, f"🗑 Deleted message\nFrom: {cached.get('sender_id')}\nText: {cached.get('text') or '[media]'}")
                record_action("anti_delete_saved", account.get("owner_id"), telegram_user_id=account.get("telegram_user_id"))

    @client.on(events.Raw(types.UpdateDeleteMessages))
    async def private_deleted_handler(update):
        current = live_account()
        if account_settings(current).get("paused") or not account_settings(current).get("anti_delete"):
            return
        for message_id in getattr(update, "messages", []) or []:
            cached = private_cache.get(int(message_id))
            if cached:
                if cached.get("suppress_delete") or is_excluded(account_settings(current), "anti_delete", cached.get("sender_id"), cached.get("sender_username", ""), cached.get("chat_id"), cached.get("chat_username", "")) or not claim_delete(cached.get("chat_id"), int(message_id)):
                    continue
                account["_event_sender_details"] = await sender_details(cached.get("sender_id"))
                account["_event_document"] = cached.get("media_path")
                account["_event_caption"] = await event_caption(
                    cached.get("chat_id"), int(cached.get("message_id", message_id)), cached.get("sender_id"), cached.get("date"),
                    f"Event: deleted message\n\nMessage:\n{cached.get('text') or '[media]'}"
                )
                account["_event_cleanup"] = lambda cached=cached, message_id=message_id: remove_cached_message(cached, int(message_id))
                await send_account_output(application, account, f"🗑 Deleted message\nFrom: {cached.get('sender_id')}\nText: {cached.get('text') or '[media]'}")
                record_action("anti_delete_saved", account.get("owner_id"), telegram_user_id=account.get("telegram_user_id"))

    @client.on(events.MessageEdited(incoming=True))
    async def edited_handler(event):
        current = live_account()
        if account_settings(current).get("paused") or not account_settings(current).get("anti_edit"):
            return
        message_id = int(event.message.id)
        key = (int(event.chat_id), message_id) if event.chat_id is not None else None
        old = message_cache.get(key) if key else next(
            (item for (cached_chat, cached_id), item in message_cache.items() if cached_id == message_id),
            None,
        )
        new_text = event.raw_text or ""
        current_chat_username = await chat_username(event.chat_id)
        if old and old.get("text") != new_text and not is_excluded(account_settings(current), "anti_edit", old.get("sender_id"), old.get("sender_username", ""), old.get("chat_id"), old.get("chat_username", current_chat_username)):
            account["_event_sender_details"] = await sender_details(event.sender_id)
            account["_event_caption"] = await event_caption(
                int(event.chat_id) if event.chat_id is not None else None,
                message_id,
                event.sender_id,
                getattr(event.message, "date", None),
                f"Event: edited message\nOld: {old.get('text') or '[media]'}\nNew: {new_text}",
            )
            await send_account_output(application, account, f"✏️ Edited message\nOld: {old.get('text') or '[media]'}\nNew: {new_text}")
            record_action("anti_edit_saved", account.get("owner_id"), telegram_user_id=account.get("telegram_user_id"))
        if key:
            message_cache[key] = {
                "text": new_text,
                "sender_id": event.sender_id,
                "sender_username": old.get("sender_username", "") if old else "",
                "chat_id": int(event.chat_id) if event.chat_id is not None else None,
                "chat_username": current_chat_username,
                "message_id": message_id,
                "date": str(getattr(event.message, "date", "")),
            }

    async def process_reaction(message, reaction, current: dict) -> None:
        settings = account_settings(current)
        if not message or not reaction:
            return
        chat_id = int(getattr(message, "chat_id", 0) or 0)
        if chat_id == int(current.get("owner_id")):
            return
        username = await sender_username(message.sender_id)
        chat_name = await chat_username(chat_id)
        if is_excluded(settings, "reactions", message.sender_id, username, chat_id, chat_name):
            return
        key = (int(message.id), int(message.sender_id or 0), reaction)
        now = time.monotonic()
        if key in reported_reactions and now - reported_reactions[key] < 10:
            return
        reported_reactions[key] = now
        media_path = None
        if getattr(message, "media", None) and not chat_is_excluded(settings, chat_id, chat_name):
            media_path = await message.download_media(file=ROOT / "account_media" / str(account.get("telegram_user_id")) / "reactions")
        cached = message_cache.get((chat_id, int(message.id)))
        if not media_path and cached and cached.get("media_path") and not chat_is_excluded(settings, chat_id, chat_name):
            media_path = cached.get("media_path")
        account["_event_caption"] = await event_caption(
            chat_id, int(message.id), message.sender_id, message.date,
            f"Event: reaction\nReaction: {reaction}\n\nMessage:\n{message.raw_text or '[media]'}",
        )
        account["_event_document"] = media_path
        await send_account_output(application, account, "Reaction")

    @client.on(events.Raw(types.UpdateMessageReactions))
    async def reaction_handler(update):
        current = live_account()
        settings = account_settings(current)
        if settings.get("paused") or not settings.get("reactions"):
            return
        recent = getattr(getattr(update, "reactions", None), "recent_reactions", None) or []
        mine = [item for item in recent if getattr(item, "my", False)]
        if not mine:
            try:
                result = await client(functions.messages.GetMessageReactionsListRequest(
                    peer=update.peer, id=update.msg_id, limit=100
                ))
                own_id = int(current.get("telegram_user_id"))
                mine = [item for item in (getattr(result, "reactions", None) or [])
                        if int(getattr(getattr(item, "peer_id", None), "user_id", 0) or 0) == own_id]
            except Exception:
                mine = []
        message = await client.get_messages(update.peer, ids=update.msg_id)
        if message and mine:
            await process_reaction(message, reaction_text(mine[-1].reaction), current)

    @client.on(events.Raw(types.UpdateBotMessageReaction))
    async def bot_reaction_handler(update):
        current = live_account()
        settings = account_settings(current)
        if settings.get("paused") or not settings.get("reactions"):
            return
        actor = getattr(update, "actor", None)
        actor_id = getattr(actor, "user_id", None) or getattr(actor, "channel_id", None) or getattr(actor, "id", None)
        if actor_id is not None and int(actor_id) != int(current.get("telegram_user_id")):
            return
        new_reactions = getattr(update, "new_reactions", None) or []
        if not new_reactions:
            return
        message = await client.get_messages(update.peer, ids=update.msg_id)
        if message:
            await process_reaction(message, reaction_text(new_reactions[-1]), current)
    record_action("userbot_handlers_registered", account.get("owner_id"), telegram_user_id=account.get("telegram_user_id"))


async def setup_account_client(client: TelegramClient, account: dict, application: Application, send_menu: bool = False) -> None:
    account_settings(account)
    await join_configured_chats(client, account)
    await register_account_handlers(client, account, application)
    if send_menu:
        await send_control_setup(application, client, account)


async def start_account_clients(application: Application) -> None:
    clients = application.bot_data.setdefault("account_clients", {})
    client_tasks = application.bot_data.setdefault("account_client_tasks", {})
    cache_tasks = application.bot_data.setdefault("media_cache_tasks", {})
    accounts = load_accounts()
    persist_accounts(accounts)
    for account in accounts:
        try:
            client = TelegramClient(StringSession(account["session"]), account["api_id"], account["api_hash"])
            await client.start()
            if not await client.is_user_authorized():
                await client.disconnect()
                continue
            await setup_account_client(client, account, application, send_menu=True)
            clients[account_key(account)] = client
            client_tasks[account_key(account)] = asyncio.create_task(client.run_until_disconnected())
            cache_tasks[account_key(account)] = asyncio.create_task(cleanup_media_cache(account))
            record_action("userbot_started", account.get("owner_id"), telegram_user_id=account.get("telegram_user_id"))
        except Exception as exc:
            logger.info("Could not restore account client: %s", exc)
            record_action("account_restore_failed", account.get("owner_id"), error=exc.__class__.__name__)


async def stop_account_clients(application: Application) -> None:
    for task in [
        *application.bot_data.get("account_client_tasks", {}).values(),
        *application.bot_data.get("media_cache_tasks", {}).values(),
    ]:
        task.cancel()
    for client in application.bot_data.get("account_clients", {}).values():
        try:
            await client.disconnect()
        except Exception:
            pass


async def close_flow(context: ContextTypes.DEFAULT_TYPE, user_id: int, disconnect: bool = True) -> None:
    flows = context.application.bot_data["flows"]
    flow = flows.pop(user_id, None)
    if disconnect and flow and flow.client:
        try:
            await flow.client.disconnect()
        except Exception:
            logger.exception("Could not close login client")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_control_owner(update.effective_user.id):
        await update.effective_message.reply_text("This control bot is private.")
        return
    account = get_account(update.effective_user.id)
    await update.effective_message.reply_text(
        control_account_text(account) if account else f"{APP_NAME}\n{APP_SIGNATURE}\n\nNo account connected.",
        reply_markup=main_menu(account),
    )


def account_settings(account: dict) -> dict:
    settings = account.setdefault("settings", {})
    settings.setdefault("vvwatch", False)
    settings.setdefault("anti_delete", False)
    settings.setdefault("anti_edit", False)
    # Reactions were removed from the pilot because Telegram updates are not
    # reliable enough for the required behavior.
    settings["reactions"] = False
    settings.setdefault("paused", False)
    settings.setdefault("excluded_chats", [])
    settings.setdefault("cache_chats", [])
    excluded = settings.setdefault("excluded_users", {})
    for feature in ("vvwatch", "anti_delete", "anti_edit"):
        excluded.setdefault(feature, [])
    return settings


def main_menu(account: dict | None = None) -> InlineKeyboardMarkup:
    if not account:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("Connect Telegram account", callback_data="connect")],
            [InlineKeyboardButton("Main menu", callback_data="main")],
        ])
    settings = account_settings(account)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("vvwatch", callback_data="feature:vvwatch"), InlineKeyboardButton("anti-delete", callback_data="feature:anti_delete")],
        [InlineKeyboardButton("anti-edit", callback_data="feature:anti_edit")],
        [InlineKeyboardButton("Ping", callback_data="ping"), InlineKeyboardButton("Runtime", callback_data="runtime")],
        [InlineKeyboardButton("Screenshot", callback_data="screenshot"), InlineKeyboardButton("Download", callback_data="download")],
        [InlineKeyboardButton("QR Code", callback_data="qr"), InlineKeyboardButton("Channels & groups", callback_data="spaces")],
        [InlineKeyboardButton("Profile Manager", callback_data="profile")],
        [InlineKeyboardButton("Settings", callback_data="settings")],
        [InlineKeyboardButton("Help", callback_data="help"), InlineKeyboardButton("Main menu", callback_data="main")],
    ])


def control_feature_text(feature: str, enabled: bool) -> str:
    details = {
        "vvwatch": "Watches incoming view-once or expiring media and sends a copy here.",
        "anti_delete": "Sends cached incoming message details here when a message is deleted.",
        "anti_edit": "Sends the old and new message text here when an incoming message is edited.",
    }
    return f"{feature.replace('_', '-')}\n\n{details[feature]}\n\nStatus: {'ON' if enabled else 'OFF'}"


def control_feature_buttons(feature: str, enabled: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("On" if not enabled else "On ✓", callback_data=f"feature_set:{feature}:on"),
            InlineKeyboardButton("Off ✓" if not enabled else "Off", callback_data=f"feature_set:{feature}:off"),
        ],
        [InlineKeyboardButton("Exclude user", callback_data=f"exclude:{feature}"), InlineKeyboardButton("Excluded users", callback_data=f"excluded:{feature}")],
        [InlineKeyboardButton("Main menu", callback_data="main")],
    ])


def control_help_buttons() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("vvwatch", callback_data="help:vvwatch")],
        [InlineKeyboardButton("anti-delete", callback_data="help:anti_delete")],
        [InlineKeyboardButton("anti-edit", callback_data="help:anti_edit")],
        [InlineKeyboardButton("Screenshot", callback_data="help:screenshot"), InlineKeyboardButton("Download", callback_data="help:download")],
        [InlineKeyboardButton("QR Code", callback_data="help:qr")],
        [InlineKeyboardButton("Channels & groups", callback_data="help:spaces")],
        [InlineKeyboardButton("Profile Manager", callback_data="help:profile")],
        [InlineKeyboardButton("help", callback_data="help:help")],
        [InlineKeyboardButton("Main menu", callback_data="main")],
    ])


def control_help_text(feature: str | None = None) -> str:
    details = {
        "vvwatch": "vvwatch\nSends incoming view-once or expiring media to this control chat.",
        "anti_delete": "anti-delete\nSends deleted incoming messages and cached media to this control chat.",
        "anti_edit": "anti-edit\nSends the old and new text when an incoming message is edited.",
        "screenshot": "Screenshot\nChoose Phone, Tablet, or Laptop, then send a website link with or without https://. The bot returns a rendered image.",
        "download": "Download\nSend a supported media URL. Videos are limited to 15 minutes. After downloading, use Send to user to upload it as a new message through the connected account.",
        "qr": "QR Code\nCreate a QR code from text or a link, or upload a QR image and the bot will read its contents.",
        "spaces": "Channels & groups\nSee live counts of channels and groups created by the connected account, inspect details, create public/private spaces, edit names/usernames/descriptions, mute or unmute notifications, generate invite links, and leave spaces with confirmation.",
        "profile": "Profile Manager\nView and update the connected account profile, privacy settings, blocked users, active sessions, profile links, and profile QR code.",
        "help": "help\nShows the available account commands.",
    }
    return details[feature] if feature else f"{APP_NAME} commands\n\nSelect a command."


def control_help_detail_buttons(feature: str) -> InlineKeyboardMarkup:
    action = feature if feature in {"screenshot", "download", "qr", "spaces", "profile"} else "main"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Open command", callback_data=action)],
        [InlineKeyboardButton("Help", callback_data="help"), InlineKeyboardButton("Main menu", callback_data="main")],
    ])


async def edit_query_message(query, text: str, reply_markup: InlineKeyboardMarkup) -> None:
    """Edit normal control messages and image-based welcome messages safely."""
    try:
        if query.message and (
            query.message.photo or query.message.document or query.message.video
            or query.message.audio or query.message.voice or query.message.animation
        ):
            await query.edit_message_caption(caption=text, reply_markup=reply_markup)
        else:
            await query.edit_message_text(text=text, reply_markup=reply_markup)
    except BadRequest:
        # Media messages can reject caption/text conversion. Keeping the
        # buttons is safer than allowing one callback to raise into the app.
        try:
            await query.edit_message_reply_markup(reply_markup=reply_markup)
        except Exception:
            pass


async def profile_client(application: Application, account: dict):
    return await get_active_or_temporary_client(application, account)


def profile_name(user) -> str:
    return " ".join(filter(None, [getattr(user, "first_name", None), getattr(user, "last_name", None)])) or "-"


async def profile_text(client: TelegramClient, account: dict) -> str:
    me = await client.get_me()
    full = await client(functions.users.GetFullUserRequest(me))
    about = getattr(full.full_user, "about", None) or "-"
    username = f"@{me.username}" if me.username else "-"
    phone = f"+{me.phone}" if getattr(me, "phone", None) else "Hidden"
    status = "Connected" if client.is_connected() else "Disconnected"
    return (
        "Profile Manager\n\n"
        f"Name: {profile_name(me)}\n"
        f"Username: {username}\n"
        f"User ID: {me.id}\n"
        f"Phone: {phone}\n"
        f"Bio: {about}\n"
        f"Connection: {status}"
    )


def profile_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Refresh profile", callback_data="profile_refresh")],
        [InlineKeyboardButton("Change name", callback_data="profile_input:name"), InlineKeyboardButton("Change bio", callback_data="profile_input:bio")],
        [InlineKeyboardButton("Change username", callback_data="profile_input:username"), InlineKeyboardButton("Change photo", callback_data="profile_photo")],
        [InlineKeyboardButton("Privacy & security", callback_data="profile_privacy")],
        [InlineKeyboardButton("Active sessions", callback_data="profile_sessions"), InlineKeyboardButton("Blocked users", callback_data="profile_blocked")],
        [InlineKeyboardButton("Profile tools", callback_data="profile_tools")],
        [InlineKeyboardButton("Back", callback_data="main"), InlineKeyboardButton("Main menu", callback_data="main")],
    ])


def profile_tools_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Profile link", callback_data="profile_link"), InlineKeyboardButton("Profile QR", callback_data="profile_qr")],
        [InlineKeyboardButton("Find user ID", callback_data="profile_input:lookup"), InlineKeyboardButton("Check username", callback_data="profile_input:check_username")],
        [InlineKeyboardButton("Look up public profile", callback_data="profile_input:lookup_profile")],
        [InlineKeyboardButton("Back", callback_data="profile"), InlineKeyboardButton("Main menu", callback_data="main")],
    ])


PROFILE_PRIVACY_KEYS = {
    "last_seen": (types.InputPrivacyKeyStatusTimestamp, "Last seen"),
    "profile_photo": (types.InputPrivacyKeyProfilePhoto, "Profile photo"),
    "phone": (types.InputPrivacyKeyPhoneNumber, "Phone number"),
    "calls": (types.InputPrivacyKeyPhoneCall, "Calls"),
    "groups": (types.InputPrivacyKeyChatInvite, "Adding to groups"),
    "find_by_phone": (types.InputPrivacyKeyAddedByPhone, "Finding by phone"),
}


def privacy_menu() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(label, callback_data=f"privacy:{key}")] for key, (_, label) in PROFILE_PRIVACY_KEYS.items()]
    rows.append([InlineKeyboardButton("Back", callback_data="profile"), InlineKeyboardButton("Main menu", callback_data="main")])
    return InlineKeyboardMarkup(rows)


async def privacy_description(client: TelegramClient, key: str) -> str:
    privacy_type, label = PROFILE_PRIVACY_KEYS[key]
    result = await client(functions.account.GetPrivacyRequest(key=privacy_type()))
    rules = getattr(result, "rules", [])
    names = []
    for rule in rules:
        names.append({
            types.PrivacyValueAllowAll: "Everyone",
            types.PrivacyValueAllowContacts: "My contacts",
            types.PrivacyValueDisallowAll: "Nobody",
            types.PrivacyValueDisallowContacts: "Contacts except selected users",
        }.get(type(rule), "Custom Telegram rule"))
    return f"{label}\n\nCurrent: {', '.join(names) or 'Telegram default'}"


def space_kind(entity) -> str:
    return "group" if isinstance(entity, types.Chat) or getattr(entity, "megagroup", False) else "channel"


async def owned_spaces(client: TelegramClient) -> tuple[list[object], list[object]]:
    channels: list[object] = []
    groups: list[object] = []
    async for dialog in client.iter_dialogs():
        entity = dialog.entity
        if isinstance(entity, types.Channel) and (getattr(entity, "creator", False) or getattr(entity, "admin_rights", None)):
            (groups if getattr(entity, "megagroup", False) else channels).append(entity)
        elif isinstance(entity, types.Chat) and getattr(entity, "creator", False):
            groups.append(entity)
    return channels, groups


def space_title(entity) -> str:
    return getattr(entity, "title", None) or "Untitled"


async def space_username_or_link(client: TelegramClient, entity) -> str:
    username = getattr(entity, "username", None)
    if username:
        return f"@{username}"
    try:
        invite = await client(functions.messages.ExportChatInviteRequest(peer=entity))
        return getattr(invite, "link", None) or "Private link unavailable"
    except Exception:
        return "Private link unavailable"


async def space_details(client: TelegramClient, entity) -> str:
    try:
        full = await client(functions.channels.GetFullChannelRequest(entity))
        members = getattr(full.full_chat, "participants_count", None)
    except Exception:
        members = None
    if members is None:
        members = getattr(entity, "participants_count", None) or "Unknown"
    kind = "Group" if space_kind(entity) == "group" else "Channel"
    identity = await space_username_or_link(client, entity)
    return f"{kind}\n\nName: {space_title(entity)}\nMembers: {members}\nUsername/link: {identity}"


def space_list_markup(kind: str, entities: list[object]) -> InlineKeyboardMarkup:
    label = "Channel" if kind == "channel" else "Group"
    rows = [[InlineKeyboardButton(f"Create {label}", callback_data=f"space_create:{kind}")]]
    rows.extend(
        [InlineKeyboardButton(f"{index}. {space_title(entity)}", callback_data=f"space_detail:{kind}:{index}")]
        for index, entity in enumerate(entities, 1)
    )
    rows.append([InlineKeyboardButton("Back", callback_data="spaces"), InlineKeyboardButton("Main menu", callback_data="main")])
    return InlineKeyboardMarkup(rows)


def space_manage_markup(kind: str, index: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("Edit name", callback_data=f"space_action:{kind}:{index}:name"), InlineKeyboardButton("Edit username", callback_data=f"space_action:{kind}:{index}:username")],
        [InlineKeyboardButton("Edit description", callback_data=f"space_action:{kind}:{index}:about")],
        [InlineKeyboardButton("Mute notifications", callback_data=f"space_action:{kind}:{index}:mute"), InlineKeyboardButton("Unmute", callback_data=f"space_action:{kind}:{index}:unmute")],
        [InlineKeyboardButton("Invite link", callback_data=f"space_action:{kind}:{index}:invite")],
        [InlineKeyboardButton("Temporary invite", callback_data=f"space_action:{kind}:{index}:temp_invite")],
    ]
    if kind == "group":
        rows.extend([
            [InlineKeyboardButton("Members", callback_data=f"space_members:{kind}:{index}"), InlineKeyboardButton("Administrators", callback_data=f"space_admins:{kind}:{index}")],
            [InlineKeyboardButton("Send message", callback_data=f"space_send:{kind}:{index}")],
        ])
    else:
        rows.extend([
            [InlineKeyboardButton("Channel settings", callback_data=f"space_settings:{kind}:{index}"), InlineKeyboardButton("Administrators", callback_data=f"space_admins:{kind}:{index}")],
            [InlineKeyboardButton("Send post", callback_data=f"space_send:{kind}:{index}")],
        ])
    rows.extend([
        [InlineKeyboardButton("Leave", callback_data=f"space_action:{kind}:{index}:leave")],
        [InlineKeyboardButton("Back", callback_data=f"space_detail:{kind}:{index}"), InlineKeyboardButton("Main menu", callback_data="main")],
    ])
    return InlineKeyboardMarkup(rows)


async def get_owned_space(client: TelegramClient, kind: str, index: int):
    channels, groups = await owned_spaces(client)
    entities = channels if kind == "channel" else groups
    position = int(index) - 1
    if kind not in {"channel", "group"} or position < 0 or position >= len(entities):
        raise ValueError("Space no longer exists")
    return entities[position]


async def update_space_notifications(client: TelegramClient, entity, muted: bool) -> None:
    peer = await client.get_input_entity(entity)
    settings = types.InputPeerNotifySettings(mute_until=2147483647 if muted else 0)
    await client(functions.account.UpdateNotifySettingsRequest(
        peer=types.InputNotifyPeer(peer=peer),
        settings=settings,
    ))


async def get_active_or_temporary_client(application: Application, account: dict):
    client = application.bot_data.get("account_clients", {}).get(account_key(account))
    temporary = False
    if not client or not client.is_connected():
        client = TelegramClient(StringSession(account["session"]), account["api_id"], account["api_hash"])
        await client.start()
        temporary = True
    return client, temporary


async def create_space(client: TelegramClient, kind: str, name: str, about: str, visibility: str, username: str | None = None):
    result = await client(functions.channels.CreateChannelRequest(
        title=name,
        about=about[:255],
        broadcast=kind == "channel",
        megagroup=kind == "group",
    ))
    entity = result.chats[0]
    if visibility == "public":
        await client(functions.channels.UpdateUsernameRequest(channel=entity, username=username))
    return entity


async def button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user_id = update.effective_user.id
    try:
        await query.answer()
    except (TimedOut, NetworkError):
        logger.info("Callback acknowledgement timed out for %s", user_id)
    if not is_control_owner(user_id):
        return
    if query.data == "connect":
        if get_account(user_id):
            await edit_query_message(query, "One account is already connected.", main_menu(get_account(user_id)))
            return
        record_action("login_started", user_id)
        await close_flow(context, user_id)
        context.application.bot_data["flows"][user_id] = LoginFlow()
        await edit_query_message(
            query,
            "Send your Telegram API ID.",
            InlineKeyboardMarkup([
                [InlineKeyboardButton("Cancel", callback_data="cancel")],
                [InlineKeyboardButton("🏠 Main menu", callback_data="main")],
            ]),
        )
    elif query.data in {"profile", "profile_refresh"}:
        account = get_account(user_id)
        if not account:
            await edit_query_message(query, "No connected account.", main_menu())
        else:
            client = None
            temporary = False
            try:
                client, temporary = await profile_client(context.application, account)
                await edit_query_message(query, await profile_text(client, account), profile_menu())
            except Exception as exc:
                logger.info("Could not load profile: %s", exc)
                await edit_query_message(query, "Could not load profile information. Try again shortly.", main_menu(account))
            finally:
                if temporary and client:
                    await client.disconnect()
    elif query.data.startswith("profile_input:"):
        action = query.data.split(":", 1)[1]
        prompts = {
            "name": "Send the new first and last name separated by a space.",
            "bio": "Send the new profile bio.",
            "username": "Send the new username without @.",
            "lookup": "Send a public username or forward a message from the user.",
            "lookup_profile": "Send a public username to look up.",
            "check_username": "Send the username to check, without @.",
            "block": "Send the username or numeric ID to block.",
        }
        context.application.bot_data["profile_requests"][user_id] = action
        await edit_query_message(query, prompts.get(action, "Send the requested value."), InlineKeyboardMarkup([
            [InlineKeyboardButton("Cancel", callback_data="profile")],
            [InlineKeyboardButton("Back", callback_data="profile")],
        ]))
    elif query.data == "profile_photo":
        context.application.bot_data["profile_requests"][user_id] = "photo"
        await edit_query_message(query, "Send the new profile photo as an image.", InlineKeyboardMarkup([
            [InlineKeyboardButton("Cancel", callback_data="profile")],
            [InlineKeyboardButton("Back", callback_data="profile")],
        ]))
    elif query.data == "profile_tools":
        await edit_query_message(query, "Profile tools", profile_tools_menu())
    elif query.data == "profile_link":
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await profile_client(context.application, account)
            me = await client.get_me()
            if not me.username:
                await edit_query_message(query, "This account has no public username.", profile_tools_menu())
            else:
                await edit_query_message(query, f"Profile link:\nhttps://t.me/{me.username}", profile_tools_menu())
        except Exception:
            await edit_query_message(query, "Could not create the profile link.", profile_tools_menu())
        finally:
            if temporary and client:
                await client.disconnect()
    elif query.data == "profile_qr":
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await profile_client(context.application, account)
            me = await client.get_me()
            if not me.username:
                await edit_query_message(query, "A public username is needed for a profile QR link.", profile_tools_menu())
            else:
                await context.bot.send_photo(user_id, make_qr_image(f"https://t.me/{me.username}"), caption=f"Profile QR\n@{me.username}", reply_markup=profile_tools_menu())
        except Exception:
            await edit_query_message(query, "Could not create the profile QR.", profile_tools_menu())
        finally:
            if temporary and client:
                await client.disconnect()
    elif query.data == "profile_privacy":
        await edit_query_message(query, "Privacy & security\n\nSelect a setting to view or change it.", privacy_menu())
    elif query.data.startswith("privacy:"):
        key = query.data.split(":", 1)[1]
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await profile_client(context.application, account)
            text = await privacy_description(client, key)
            await edit_query_message(query, text, InlineKeyboardMarkup([
                [InlineKeyboardButton("Everyone", callback_data=f"privacy_set:{key}:all"), InlineKeyboardButton("Contacts", callback_data=f"privacy_set:{key}:contacts")],
                [InlineKeyboardButton("Nobody", callback_data=f"privacy_set:{key}:none")],
                [InlineKeyboardButton("Back", callback_data="profile_privacy"), InlineKeyboardButton("Main menu", callback_data="main")],
            ]))
        except Exception:
            await edit_query_message(query, "Telegram could not load this privacy setting.", privacy_menu())
        finally:
            if temporary and client:
                await client.disconnect()
    elif query.data.startswith("privacy_set:"):
        _, key, value = query.data.split(":", 2)
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await profile_client(context.application, account)
            privacy_type, label = PROFILE_PRIVACY_KEYS[key]
            rules = {"all": types.InputPrivacyValueAllowAll(), "contacts": types.InputPrivacyValueAllowContacts(), "none": types.InputPrivacyValueDisallowAll()}
            await client(functions.account.SetPrivacyRequest(key=privacy_type(), rules=[rules[value]]))
            await edit_query_message(query, f"{label} updated successfully.", privacy_menu())
        except Exception as exc:
            logger.info("Privacy update failed: %s", exc)
            await edit_query_message(query, "Telegram rejected that privacy change. Try again later.", privacy_menu())
        finally:
            if temporary and client:
                await client.disconnect()
    elif query.data == "profile_sessions":
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await profile_client(context.application, account)
            result = await client(functions.account.GetAuthorizationsRequest())
            auths = getattr(result, "authorizations", [])
            lines = ["Active Telegram sessions\n"]
            rows = []
            for index, auth in enumerate(auths, 1):
                current = " (current)" if getattr(auth, "current", False) else ""
                lines.append(f"{index}. {getattr(auth, 'device_model', 'Unknown')} / {getattr(auth, 'platform', 'Unknown')} / {getattr(auth, 'country', '-')}{current}")
                if not getattr(auth, "current", False):
                    rows.append([InlineKeyboardButton(f"Terminate {index}", callback_data=f"profile_session_kill:{getattr(auth, 'hash', 0)}")])
            rows.append([InlineKeyboardButton("Back", callback_data="profile"), InlineKeyboardButton("Main menu", callback_data="main")])
            await edit_query_message(query, "\n".join(lines), InlineKeyboardMarkup(rows))
        except Exception:
            await edit_query_message(query, "Could not load active sessions.", profile_menu())
        finally:
            if temporary and client:
                await client.disconnect()
    elif query.data == "profile_blocked":
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await profile_client(context.application, account)
            result = await client(functions.contacts.GetBlockedRequest(offset=0, limit=100))
            rows = [[InlineKeyboardButton("Block user", callback_data="profile_input:block")]]
            lines = ["Blocked users\n"]
            for item in getattr(result, "blocked", []) or []:
                blocked_user = getattr(item, "peer_id", None)
                blocked_id = getattr(blocked_user, "user_id", None)
                entity = await client.get_entity(blocked_user) if blocked_user else None
                label = f"@{entity.username}" if entity and getattr(entity, "username", None) else str(blocked_id or "Unknown")
                lines.append(f"• {label}")
                if blocked_id:
                    rows.append([InlineKeyboardButton(f"Unblock {label}", callback_data=f"profile_unblock:{blocked_id}")])
            rows.append([InlineKeyboardButton("Back", callback_data="profile"), InlineKeyboardButton("Main menu", callback_data="main")])
            await edit_query_message(query, "\n".join(lines), InlineKeyboardMarkup(rows))
        except Exception:
            await edit_query_message(query, "Could not load blocked users.", profile_menu())
        finally:
            if temporary and client:
                await client.disconnect()
    elif query.data.startswith("profile_unblock:"):
        await edit_query_message(query, "Unblock this user?", InlineKeyboardMarkup([
            [InlineKeyboardButton("Confirm unblock", callback_data=query.data.replace("profile_unblock:", "profile_unblock_confirm:"))],
            [InlineKeyboardButton("Back", callback_data="profile_blocked")],
        ]))
    elif query.data.startswith("profile_unblock_confirm:"):
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await profile_client(context.application, account)
            entity = await client.get_entity(int(query.data.rsplit(":", 1)[1]))
            await client(functions.contacts.UnblockRequest(id=entity))
            await edit_query_message(query, "User unblocked.", profile_menu())
        except Exception:
            await edit_query_message(query, "Could not unblock that user.", profile_menu())
        finally:
            if temporary and client:
                await client.disconnect()
    elif query.data.startswith("profile_session_kill:"):
        await edit_query_message(query, "Terminate this Telegram session?", InlineKeyboardMarkup([
            [InlineKeyboardButton("Confirm termination", callback_data=query.data.replace("profile_session_kill:", "profile_session_kill_confirm:"))],
            [InlineKeyboardButton("Back", callback_data="profile_sessions")],
        ]))
    elif query.data.startswith("profile_session_kill_confirm:"):
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await profile_client(context.application, account)
            await client(functions.account.ResetAuthorizationRequest(hash=int(query.data.rsplit(":", 1)[1])))
            await edit_query_message(query, "Session terminated.", profile_menu())
        except Exception:
            await edit_query_message(query, "Could not terminate that session.", profile_menu())
        finally:
            if temporary and client:
                await client.disconnect()
    elif query.data == "spaces":
        account = get_account(user_id)
        if not account:
            await edit_query_message(query, "No connected account.", main_menu())
        else:
            client = None
            temporary = False
            try:
                client, temporary = await get_active_or_temporary_client(context.application, account)
                channels, groups = await owned_spaces(client)
                context.application.bot_data.setdefault("owned_spaces", {})[user_id] = {"channel": channels, "group": groups}
                await edit_query_message(
                    query,
                    "Channels and groups you own. Click to manage.",
                    InlineKeyboardMarkup([
                        [InlineKeyboardButton(f"CHANNEL ({len(channels)})", callback_data="space_list:channel"), InlineKeyboardButton(f"GROUPS ({len(groups)})", callback_data="space_list:group")],
                        [InlineKeyboardButton("Create Channel", callback_data="space_create:channel"), InlineKeyboardButton("Create Group", callback_data="space_create:group")],
                        [InlineKeyboardButton("Back", callback_data="main"), InlineKeyboardButton("Main menu", callback_data="main")],
                    ]),
                )
            except Exception as exc:
                logger.info("Could not load owned spaces: %s", exc)
                await edit_query_message(query, "Could not load channels and groups. Try again shortly.", main_menu(account))
            finally:
                if temporary and client:
                    await client.disconnect()
    elif query.data.startswith("space_list:"):
        kind = query.data.split(":", 1)[1]
        account = get_account(user_id)
        if not account or kind not in {"channel", "group"}:
            await edit_query_message(query, "No connected account.", main_menu(account))
        else:
            client = None
            temporary = False
            try:
                client, temporary = await get_active_or_temporary_client(context.application, account)
                channels, groups = await owned_spaces(client)
                entities = channels if kind == "channel" else groups
                context.application.bot_data.setdefault("owned_spaces", {})[user_id] = {"channel": channels, "group": groups}
                label = "channels" if kind == "channel" else "groups"
                await edit_query_message(query, f"Your {label}.", space_list_markup(kind, entities))
            except Exception as exc:
                logger.info("Could not load owned %s: %s", kind, exc)
                await edit_query_message(query, "Could not load that list. Try again shortly.", main_menu(account))
            finally:
                if temporary and client:
                    await client.disconnect()
    elif query.data.startswith("space_detail:"):
        _, kind, index_text = query.data.split(":", 2)
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            index = int(index_text) - 1
            client, temporary = await get_active_or_temporary_client(context.application, account)
            channels, groups = await owned_spaces(client)
            entities = channels if kind == "channel" else groups
            if index < 0 or index >= len(entities):
                raise ValueError("Space no longer exists")
            await edit_query_message(query, await space_details(client, entities[index]), InlineKeyboardMarkup([
                [InlineKeyboardButton("Manage", callback_data=f"space_manage:{kind}:{index + 1}")],
                [InlineKeyboardButton("Back", callback_data=f"space_list:{kind}"), InlineKeyboardButton("Main menu", callback_data="main")],
            ]))
        except Exception as exc:
            logger.info("Could not load space details: %s", exc)
            await edit_query_message(query, "Could not load those details. Try again shortly.", main_menu(account))
        finally:
            if temporary and client:
                await client.disconnect()
    elif query.data.startswith("space_manage:"):
        _, kind, index_text = query.data.split(":", 2)
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await get_active_or_temporary_client(context.application, account)
            entity = await get_owned_space(client, kind, int(index_text))
            await edit_query_message(query, f"Manage {space_title(entity)}", space_manage_markup(kind, int(index_text)))
        except Exception as exc:
            logger.info("Could not open space management: %s", exc)
            await edit_query_message(query, "Could not open management. Try again shortly.", main_menu(account))
        finally:
            if temporary and client:
                await client.disconnect()
    elif query.data.startswith("space_members:"):
        _, kind, index_text = query.data.split(":", 2)
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await get_active_or_temporary_client(context.application, account)
            entity = await get_owned_space(client, kind, int(index_text))
            participants = await client.get_participants(entity, limit=20)
            lines = [f"Members of {space_title(entity)}\n"]
            for member in participants:
                label = f"@{member.username}" if getattr(member, "username", None) else profile_name(member)
                lines.append(f"• {label} ({member.id})")
            await edit_query_message(query, "\n".join(lines), InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data=f"space_manage:{kind}:{index_text}"), InlineKeyboardButton("Main menu", callback_data="main")]]))
        except Exception:
            await edit_query_message(query, "Telegram did not allow loading members.", main_menu(account))
        finally:
            if temporary and client:
                await client.disconnect()
    elif query.data.startswith("space_admins:"):
        _, kind, index_text = query.data.split(":", 2)
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await get_active_or_temporary_client(context.application, account)
            entity = await get_owned_space(client, kind, int(index_text))
            admins = await client.get_participants(entity, filter=types.ChannelParticipantsAdmins(), limit=100)
            lines = [f"Administrators of {space_title(entity)}\n"]
            for admin in admins:
                label = f"@{admin.username}" if getattr(admin, "username", None) else profile_name(admin)
                lines.append(f"• {label} ({admin.id})")
            await edit_query_message(query, "\n".join(lines), InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data=f"space_manage:{kind}:{index_text}"), InlineKeyboardButton("Main menu", callback_data="main")]]))
        except Exception:
            await edit_query_message(query, "Telegram did not allow loading administrators.", main_menu(account))
        finally:
            if temporary and client:
                await client.disconnect()
    elif query.data.startswith("space_send:"):
        _, kind, index_text = query.data.split(":", 2)
        context.application.bot_data["space_message"][user_id] = {"kind": kind, "index": int(index_text)}
        await edit_query_message(query, "Send the message to publish.", InlineKeyboardMarkup([
            [InlineKeyboardButton("Cancel", callback_data=f"space_manage:{kind}:{index_text}")],
            [InlineKeyboardButton("Main menu", callback_data="main")],
        ]))
    elif query.data.startswith("space_settings:"):
        _, kind, index_text = query.data.split(":", 2)
        await edit_query_message(query, "Supported chat settings are available through the privacy and notification controls below.", InlineKeyboardMarkup([
            [InlineKeyboardButton("Mute", callback_data=f"space_action:{kind}:{index_text}:mute"), InlineKeyboardButton("Unmute", callback_data=f"space_action:{kind}:{index_text}:unmute")],
            [InlineKeyboardButton("Back", callback_data=f"space_manage:{kind}:{index_text}"), InlineKeyboardButton("Main menu", callback_data="main")],
        ]))
    elif query.data.startswith("space_action:"):
        _, kind, index_text, action = query.data.split(":", 3)
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await get_active_or_temporary_client(context.application, account)
            entity = await get_owned_space(client, kind, int(index_text))
            index = int(index_text)
            if action in {"name", "username", "about", "temp_invite"}:
                context.application.bot_data["space_action"][user_id] = {"kind": kind, "index": index, "action": action}
                prompt = {"name": "Send the new name.", "username": "Send the new public username without @, or send private to remove it.", "about": "Send the new description.", "temp_invite": "Send invite limit and duration in hours. Example: 50 24"}[action]
                await edit_query_message(query, prompt, InlineKeyboardMarkup([
                    [InlineKeyboardButton("Cancel", callback_data="cancel")],
                    [InlineKeyboardButton("Back", callback_data=f"space_manage:{kind}:{index}")],
                ]))
            elif action in {"mute", "unmute"}:
                await update_space_notifications(client, entity, action == "mute")
                await edit_query_message(query, f"Notifications {'muted' if action == 'mute' else 'unmuted'}.", space_manage_markup(kind, index))
            elif action == "invite":
                link = await space_username_or_link(client, entity)
                await edit_query_message(query, f"Invite link / username:\n\n{link}", space_manage_markup(kind, index))
            elif action == "leave":
                await edit_query_message(query, f"Leave {space_title(entity)}?\nThis removes it from the connected account.", InlineKeyboardMarkup([
                    [InlineKeyboardButton("Confirm leave", callback_data=f"space_leave:{kind}:{index}"), InlineKeyboardButton("Cancel", callback_data=f"space_manage:{kind}:{index}")],
                ]))
        except Exception as exc:
            logger.info("Could not perform space action: %s", exc)
            await edit_query_message(query, "That action failed. Check the account permissions and try again.", main_menu(account))
        finally:
            if temporary and client:
                await client.disconnect()
    elif query.data.startswith("space_leave:"):
        _, kind, index_text = query.data.split(":", 2)
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await get_active_or_temporary_client(context.application, account)
            entity = await get_owned_space(client, kind, int(index_text))
            await client.delete_dialog(entity)
            await edit_query_message(query, "Left successfully.", InlineKeyboardMarkup([
                [InlineKeyboardButton("Back", callback_data="spaces"), InlineKeyboardButton("Main menu", callback_data="main")],
            ]))
        except Exception as exc:
            logger.info("Could not leave space: %s", exc)
            await edit_query_message(query, "Could not leave it. Try again shortly.", main_menu(account))
        finally:
            if temporary and client:
                await client.disconnect()
    elif query.data.startswith("space_create:"):
        kind = query.data.split(":", 1)[1]
        context.application.bot_data["space_creation"][user_id] = {"kind": kind, "step": "name"}
        await edit_query_message(query, f"Send the {kind} name.", InlineKeyboardMarkup([
            [InlineKeyboardButton("Cancel", callback_data="cancel")],
            [InlineKeyboardButton("Back", callback_data=f"space_list:{kind}")],
        ]))
    elif query.data.startswith("space_skip_about:"):
        kind = query.data.split(":", 1)[1]
        flow = context.application.bot_data["space_creation"].get(user_id)
        if flow and flow.get("kind") == kind:
            flow["about"] = ""
            flow["step"] = "visibility"
            await edit_query_message(query, "Choose visibility.", InlineKeyboardMarkup([
                [InlineKeyboardButton("Public", callback_data=f"space_visibility:{kind}:public"), InlineKeyboardButton("Private", callback_data=f"space_visibility:{kind}:private")],
                [InlineKeyboardButton("Cancel", callback_data="cancel")],
            ]))
    elif query.data.startswith("space_visibility:"):
        _, kind, visibility = query.data.split(":", 2)
        flow = context.application.bot_data["space_creation"].get(user_id)
        if not flow or flow.get("kind") != kind:
            await edit_query_message(query, "Start the creation flow again.", main_menu(get_account(user_id)))
        elif visibility == "public":
            flow["step"] = "username"
            flow["visibility"] = visibility
            await edit_query_message(query, "Send the public username without @.", InlineKeyboardMarkup([
                [InlineKeyboardButton("Cancel", callback_data="cancel")],
                [InlineKeyboardButton("Back", callback_data=f"space_create:{kind}")],
            ]))
        else:
            flow["visibility"] = "private"
            await edit_query_message(query, f"Create this private {kind}?\n\nName: {flow.get('name')}\nDescription: {flow.get('about') or '-'}", InlineKeyboardMarkup([
                [InlineKeyboardButton("Confirm create", callback_data=f"space_confirm:{kind}:private")],
                [InlineKeyboardButton("Back", callback_data=f"space_list:{kind}"), InlineKeyboardButton("Cancel", callback_data="cancel")],
            ]))
    elif query.data.startswith("space_confirm:"):
        _, kind, visibility = query.data.split(":", 2)
        flow = context.application.bot_data["space_creation"].get(user_id)
        account = get_account(user_id)
        if not flow or flow.get("kind") != kind:
            await edit_query_message(query, "Creation details expired. Start again.", main_menu(account))
        else:
            client = None
            temporary = False
            try:
                await query.edit_message_text("Creating…")
                client, temporary = await get_active_or_temporary_client(context.application, account)
                entity = await create_space(client, kind, flow["name"], flow.get("about", ""), visibility, flow.get("username"))
                verified = await client.get_entity(entity)
                context.application.bot_data["space_creation"].pop(user_id, None)
                await context.bot.edit_message_text(chat_id=user_id, message_id=query.message.message_id, text=f"{kind.title()} created successfully.\n\n{await space_details(client, verified)}", reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("Open management list", callback_data=f"space_list:{kind}")],
                    [InlineKeyboardButton("Back", callback_data=f"space_list:{kind}"), InlineKeyboardButton("Main menu", callback_data="main")],
                ]))
            except Exception as exc:
                logger.info("Could not create %s: %s", kind, exc)
                await edit_query_message(query, f"Creation failed: {str(exc)[:300]}", main_menu(account))
            finally:
                if temporary and client:
                    await client.disconnect()
    elif query.data == "qr":
        await edit_query_message(query, "What would you like to do?", InlineKeyboardMarkup([
            [InlineKeyboardButton("Create QR", callback_data="qr_create"), InlineKeyboardButton("Read QR", callback_data="qr_read")],
            [InlineKeyboardButton("Main menu", callback_data="main")],
        ]))
    elif query.data == "qr_create":
        context.application.bot_data["qr_requests"][user_id] = "create"
        await edit_query_message(query, "Send the text or link for the QR code.", InlineKeyboardMarkup([
            [InlineKeyboardButton("Cancel", callback_data="cancel")],
            [InlineKeyboardButton("QR Code", callback_data="qr")],
        ]))
    elif query.data == "qr_read":
        context.application.bot_data["qr_requests"][user_id] = "read"
        await edit_query_message(query, "Send the QR code image.", InlineKeyboardMarkup([
            [InlineKeyboardButton("Cancel", callback_data="cancel")],
            [InlineKeyboardButton("QR Code", callback_data="qr")],
        ]))
    elif query.data == "download":
        context.application.bot_data["download_requests"][user_id] = True
        await edit_query_message(query, "Send a video or media link. Maximum length: 15 minutes.", InlineKeyboardMarkup([
            [InlineKeyboardButton("Cancel", callback_data="cancel")],
            [InlineKeyboardButton("Main menu", callback_data="main")],
        ]))
    elif query.data == "download_send_to":
        if user_id not in context.application.bot_data.get("download_results", {}):
            await edit_query_message(query, "Download is no longer available.", main_menu(get_account(user_id)))
        else:
            context.application.bot_data["send_to_requests"][user_id] = True
            await edit_query_message(query, "Send the recipient username, for example @username.", InlineKeyboardMarkup([
                [InlineKeyboardButton("Cancel", callback_data="cancel")],
                [InlineKeyboardButton("Main menu", callback_data="main")],
            ]))
    elif query.data == "download_done":
        result = context.application.bot_data["download_results"].pop(user_id, None)
        if result:
            Path(result).unlink(missing_ok=True)
        await edit_query_message(query, "Done.", main_menu(get_account(user_id)))
    elif query.data == "screenshot":
        await edit_query_message(query, "What device type do you want to screenshot in?", InlineKeyboardMarkup([
            [InlineKeyboardButton("Tablet", callback_data="screenshot_device:tablet"), InlineKeyboardButton("Phone", callback_data="screenshot_device:phone")],
            [InlineKeyboardButton("Laptop", callback_data="screenshot_device:laptop")],
            [InlineKeyboardButton("Main menu", callback_data="main")],
        ]))
    elif query.data.startswith("screenshot_device:"):
        device = query.data.split(":", 1)[1]
        if device not in SCREENSHOT_DEVICE_WIDTHS:
            await edit_query_message(query, "Choose a valid device type.", main_menu(get_account(user_id)))
        else:
            context.application.bot_data["screenshot_requests"][user_id] = device
            await edit_query_message(query, f"Send the website link for the {device} screenshot.", InlineKeyboardMarkup([
                [InlineKeyboardButton("Cancel", callback_data="cancel")],
                [InlineKeyboardButton("Main menu", callback_data="main")],
            ]))
    elif query.data == "settings":
        account = get_account(user_id)
        if not account:
            await edit_query_message(query, "No connected account.", main_menu())
        else:
            settings = account_settings(account)
            await edit_query_message(query, "Settings\n\nAccount and cache controls.", InlineKeyboardMarkup([
                [InlineKeyboardButton("Resume account" if settings.get("paused") else "Pause account", callback_data="resume" if settings.get("paused") else "pause")],
                [InlineKeyboardButton("Media cache", callback_data="media_cache")],
                [InlineKeyboardButton("Delete account", callback_data="delete")],
                [InlineKeyboardButton("Main menu", callback_data="main")],
            ]))
    elif query.data == "media_cache":
        account = get_account(user_id)
        if not account:
            await edit_query_message(query, "No connected account.", main_menu())
        else:
            await edit_query_message(query, "Media cache\n\nNothing is cached by default. Add only the chats whose media you want to monitor.", InlineKeyboardMarkup([
                [InlineKeyboardButton("Add chat to cache", callback_data="add_cache_chat"), InlineKeyboardButton("Remove chat", callback_data="remove_cache_chat")],
                [InlineKeyboardButton("List allowed chats", callback_data="list_cache_chats")],
                [InlineKeyboardButton("Clear cached media", callback_data="clear_cache")],
                [InlineKeyboardButton("Settings", callback_data="settings"), InlineKeyboardButton("Main menu", callback_data="main")],
            ]))
    elif query.data == "clear_cache":
        await edit_query_message(query, "Clear all cached deleted media for this account?\nThis cannot be undone.", InlineKeyboardMarkup([
            [InlineKeyboardButton("Confirm clear cache", callback_data="clear_cache_confirm")],
            [InlineKeyboardButton("Back", callback_data="media_cache"), InlineKeyboardButton("Main menu", callback_data="main")],
        ]))
    elif query.data == "clear_cache_confirm":
        account = get_account(user_id)
        if not account:
            await edit_query_message(query, "No connected account.", main_menu())
        else:
            files, bytes_cleared = clear_media_cache_files(account)
            clearer = context.application.bot_data.get("cache_clearers", {}).get(account_key(account))
            if clearer:
                await clearer()
            size_mb = bytes_cleared / (1024 * 1024)
            await edit_query_message(query, f"Cache cleared.\n\nFiles removed: {files}\nSpace freed: {size_mb:.2f} MB", InlineKeyboardMarkup([
                [InlineKeyboardButton("Media cache", callback_data="media_cache"), InlineKeyboardButton("Main menu", callback_data="main")],
            ]))
    elif query.data in {"add_cache_chat", "remove_cache_chat"}:
        account = get_account(user_id)
        if not account:
            await edit_query_message(query, "No connected account.", main_menu())
        else:
            context.application.bot_data["chat_requests"][user_id] = "add" if query.data == "add_cache_chat" else "remove"
            await edit_query_message(query, "Send the chat username or numeric chat ID.", InlineKeyboardMarkup([
                [InlineKeyboardButton("Cancel", callback_data="cancel")],
                [InlineKeyboardButton("Media cache", callback_data="media_cache")],
            ]))
    elif query.data == "list_cache_chats":
        account = get_account(user_id)
        if not account:
            await edit_query_message(query, "No connected account.", main_menu())
        else:
            allowed = account_settings(account).get("cache_chats", [])
            excluded = allowed
            listed = "\n".join(f"• {item}" for item in excluded) or "None"
            await edit_query_message(query, f"Chats allowed for media caching\n\n{listed}", InlineKeyboardMarkup([
                [InlineKeyboardButton("Media cache", callback_data="media_cache"), InlineKeyboardButton("Main menu", callback_data="main")],
            ]))
    elif query.data == "main":
        context.application.bot_data["exclude_requests"].pop(user_id, None)
        context.application.bot_data["chat_requests"].pop(user_id, None)
        context.application.bot_data["screenshot_requests"].pop(user_id, None)
        context.application.bot_data["download_requests"].pop(user_id, None)
        context.application.bot_data["send_to_requests"].pop(user_id, None)
        context.application.bot_data["qr_requests"].pop(user_id, None)
        context.application.bot_data["space_creation"].pop(user_id, None)
        context.application.bot_data["space_action"].pop(user_id, None)
        context.application.bot_data["profile_requests"].pop(user_id, None)
        context.application.bot_data["space_message"].pop(user_id, None)
        await close_flow(context, user_id)
        account = get_account(user_id)
        await edit_query_message(
            query,
            control_account_text(account) if account else f"{APP_NAME}\n{APP_SIGNATURE}\n\nNo account connected.",
            main_menu(account),
        )
    elif query.data == "help":
        account = get_account(user_id)
        if not account:
            await edit_query_message(query, "Connect an account first.", main_menu())
        else:
            await edit_query_message(query, control_help_text(), control_help_buttons())
    elif query.data.startswith("help:"):
        feature = query.data.split(":", 1)[1]
        if feature in {"screenshot", "download", "qr", "spaces", "profile"}:
            await edit_query_message(query, control_help_text(feature), control_help_detail_buttons(feature))
        else:
            await edit_query_message(query, control_help_text(feature), control_feature_buttons(feature, bool(account_settings(get_account(user_id) or {}).get(feature, False))) if feature != "help" else control_help_buttons())
    elif query.data.startswith("exclude:"):
        feature = query.data.split(":", 1)[1]
        if feature not in {"vvwatch", "anti_delete", "anti_edit"} or not get_account(user_id):
            await edit_query_message(query, "No connected account.", main_menu(get_account(user_id)))
        else:
            context.application.bot_data["exclude_requests"][user_id] = feature
            await edit_query_message(query, f"Send the username to exclude for {feature}.\nExample: @username", InlineKeyboardMarkup([
                [InlineKeyboardButton("Cancel", callback_data="cancel")],
                [InlineKeyboardButton("Main menu", callback_data="main")],
            ]))
    elif query.data.startswith("excluded:"):
        feature = query.data.split(":", 1)[1]
        account = get_account(user_id)
        if not account or feature not in {"vvwatch", "anti_delete", "anti_edit"}:
            await edit_query_message(query, "No connected account.", main_menu(account))
        else:
            users = account_settings(account).get("excluded_users", {}).get(feature, [])
            rows = [[InlineKeyboardButton(f"Remove @{name}", callback_data=f"excluded_remove:{feature}:{name}")] for name in users]
            rows.append([InlineKeyboardButton("Add user", callback_data=f"exclude:{feature}")])
            rows.append([InlineKeyboardButton("Back", callback_data=f"feature:{feature}"), InlineKeyboardButton("Main menu", callback_data="main")])
            await edit_query_message(query, f"Excluded users for {feature}\n\n" + ("\n".join(f"@{name}" for name in users) or "None"), InlineKeyboardMarkup(rows))
    elif query.data.startswith("excluded_remove:"):
        _, feature, username = query.data.split(":", 2)
        account = get_account(user_id)
        if account:
            settings = account_settings(account)
            users = settings.get("excluded_users", {}).get(feature, [])
            settings["excluded_users"][feature] = [item for item in users if item.lower() != username.lower()]
            save_account_settings(account, excluded_users=settings["excluded_users"])
            await edit_query_message(query, f"@{username} added back.", control_feature_buttons(feature, bool(settings.get(feature))))
    elif query.data.startswith("feature:"):
        feature = query.data.split(":", 1)[1]
        account = get_account(user_id)
        if not account or feature not in {"vvwatch", "anti_delete", "anti_edit"}:
            await edit_query_message(query, "No connected account.", main_menu())
        else:
            enabled = bool(account_settings(account).get(feature))
            await edit_query_message(query, control_feature_text(feature, enabled), control_feature_buttons(feature, enabled))
    elif query.data.startswith("feature_set:"):
        _, feature, state = query.data.split(":", 2)
        account = get_account(user_id)
        if not account or feature not in {"vvwatch", "anti_delete", "anti_edit"}:
            await edit_query_message(query, "No connected account.", main_menu())
        else:
            enabled = state == "on"
            save_account_settings(account, **{feature: enabled})
            record_action("account_feature_changed", user_id, feature=feature, enabled=enabled)
            await edit_query_message(query, control_feature_text(feature, enabled), control_feature_buttons(feature, enabled))
    elif query.data in {"pause", "resume"}:
        account = get_account(user_id)
        if not account:
            await edit_query_message(query, "No connected account.", main_menu())
        else:
            paused = query.data == "pause"
            save_account_settings(account, paused=paused)
            record_action("account_paused" if paused else "account_resumed", user_id, telegram_user_id=account.get("telegram_user_id"))
            await edit_query_message(query, control_account_text(account), main_menu(account))
    elif query.data == "delete":
        account = get_account(user_id)
        if not account:
            await edit_query_message(query, "No connected account.", main_menu())
        else:
            await edit_query_message(
                query,
                "Delete this account?\nThis cannot be undone.",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("❌ Delete permanently", callback_data="delete_confirm")],
                    [InlineKeyboardButton("Keep account", callback_data="main")],
                    [InlineKeyboardButton("🏠 Main menu", callback_data="main")],
                ]),
            )
    elif query.data == "delete_confirm":
        account = get_account(user_id)
        if not account:
            await edit_query_message(query, "No connected account.", main_menu())
        else:
            key = account_key(account)
            task = context.application.bot_data.get("account_client_tasks", {}).pop(key, None)
            if task:
                task.cancel()
            cache_task = context.application.bot_data.get("media_cache_tasks", {}).pop(key, None)
            if cache_task:
                cache_task.cancel()
            client = context.application.bot_data.get("account_clients", {}).pop(key, None)
            if client:
                await client.disconnect()
            context.application.bot_data.get("cache_clearers", {}).pop(key, None)
            persist_accounts([item for item in load_accounts() if account_key(item) != account_key(account)])
            record_action("account_deleted", user_id, telegram_user_id=account.get("telegram_user_id"))
            await edit_query_message(query, "Account deleted.", main_menu())
    elif query.data == "ping":
        account = get_account(user_id)
        if not account:
            await edit_query_message(query, "No connected account.", main_menu())
        elif account_settings(account).get("paused"):
            await edit_query_message(query, "Account is paused.", main_menu(account))
        else:
            client = context.application.bot_data.get("account_clients", {}).get(account_key(account))
            temporary = False
            try:
                if not client:
                    client = TelegramClient(StringSession(account["session"]), account["api_id"], account["api_hash"])
                    await client.start()
                    temporary = True
                started = time.perf_counter()
                me = await client.get_me()
                latency_ms = (time.perf_counter() - started) * 1000
                ping_text = f"TG Account Pilot ping! 😂\nPong! {latency_ms / 1000:.2f} seconds 🏓"
                try:
                    await client.send_message("me", ping_text)
                except Exception as exc:
                    logger.info("Could not save ping result: %s", exc)
                await context.bot.send_message(
                    user_id,
                    "Ponged! 🏓 Check your Telegram Saved Messages.",
                    reply_markup=main_menu(account),
                )
                record_action("ping_saved", user_id, telegram_user_id=me.id, latency_ms=round(latency_ms))
                await edit_query_message(query, control_account_text(account), main_menu(account))
            except Exception as exc:
                record_action("ping_failed", user_id, error=exc.__class__.__name__)
                await edit_query_message(query, "Ping failed.", main_menu(account))
            finally:
                if temporary and client:
                    await client.disconnect()
    elif query.data == "runtime":
        await edit_query_message(query, f"Runtime: {format_runtime(time.monotonic() - START_TIME)}", main_menu(get_account(user_id)))
    elif query.data == "cancel":
        context.application.bot_data["exclude_requests"].pop(user_id, None)
        context.application.bot_data["chat_requests"].pop(user_id, None)
        context.application.bot_data["screenshot_requests"].pop(user_id, None)
        context.application.bot_data["download_requests"].pop(user_id, None)
        context.application.bot_data["send_to_requests"].pop(user_id, None)
        context.application.bot_data["qr_requests"].pop(user_id, None)
        context.application.bot_data["space_creation"].pop(user_id, None)
        context.application.bot_data["space_action"].pop(user_id, None)
        context.application.bot_data["profile_requests"].pop(user_id, None)
        context.application.bot_data["space_message"].pop(user_id, None)
        record_action("login_cancelled", user_id)
        await close_flow(context, user_id)
        await edit_query_message(query, "Login cancelled.", main_menu(get_account(user_id)))


async def message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_control_owner(user_id):
        await update.effective_message.reply_text("This control bot is private.")
        return

    space_message = context.application.bot_data["space_message"].get(user_id)
    if space_message:
        text = (update.effective_message.text or "").strip()
        if not text:
            await update.effective_message.reply_text("Send a text message.")
            return
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await get_active_or_temporary_client(context.application, account)
            entity = await get_owned_space(client, space_message["kind"], int(space_message["index"]))
            await client.send_message(entity, text)
            context.application.bot_data["space_message"].pop(user_id, None)
            await update.effective_message.reply_text("Message sent.", reply_markup=space_manage_markup(space_message["kind"], int(space_message["index"])))
        except Exception as exc:
            logger.info("Space message failed: %s", exc)
            await update.effective_message.reply_text(f"Message could not be sent: {str(exc)[:250]}")
        finally:
            if temporary and client:
                await client.disconnect()
        return

    profile_request = context.application.bot_data["profile_requests"].get(user_id)
    if profile_request and profile_request != "photo":
        value = (update.effective_message.text or "").strip()
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await profile_client(context.application, account)
            if profile_request == "name":
                parts = value.split(maxsplit=1)
                if not parts or len(parts[0]) > 64:
                    raise ValueError("Invalid name")
                await client(functions.account.UpdateProfileRequest(first_name=parts[0], last_name=parts[1] if len(parts) > 1 else ""))
                result = "Profile name updated."
            elif profile_request == "bio":
                await client(functions.account.UpdateProfileRequest(about=value[:70]))
                result = "Profile bio updated."
            elif profile_request == "username":
                username = value.lstrip("@").lower()
                if not re.fullmatch(r"[a-z][a-z0-9_]{4,31}", username):
                    raise ValueError("Username must be 5–32 characters and use letters, numbers, or underscores.")
                available = await client(functions.account.CheckUsernameRequest(username=username))
                if not available:
                    raise ValueError("That username is already occupied.")
                await client(functions.account.UpdateUsernameRequest(username=username))
                result = f"Username updated to @{username}."
            elif profile_request in {"lookup", "lookup_profile"}:
                entity = await client.get_entity(value.lstrip("@"))
                result = f"Profile lookup\n\nName: {profile_name(entity)}\nUsername: @{getattr(entity, 'username', None) or '-'}\nUser ID: {entity.id}"
            elif profile_request == "check_username":
                username = value.lstrip("@").lower()
                if not re.fullmatch(r"[a-z][a-z0-9_]{4,31}", username):
                    raise ValueError("Username must be 5–32 characters and use letters, numbers, or underscores.")
                result = f"@{username} is {'available' if await client(functions.account.CheckUsernameRequest(username=username)) else 'not available'}."
            elif profile_request == "block":
                entity = await client.get_entity(value)
                await client(functions.contacts.BlockRequest(id=entity))
                result = "User blocked."
            else:
                result = "Profile operation completed."
            context.application.bot_data["profile_requests"].pop(user_id, None)
            await update.effective_message.reply_text(result, reply_markup=profile_menu())
        except errors.UsernameOccupiedError:
            await update.effective_message.reply_text("That username is occupied. Send another username.")
        except errors.UsernameInvalidError:
            await update.effective_message.reply_text("Telegram rejected that username. Send another one.")
        except Exception as exc:
            logger.info("Profile operation failed: %s", exc)
            await update.effective_message.reply_text(f"Profile operation failed: {str(exc)[:250]}", reply_markup=profile_menu())
        finally:
            if temporary and client:
                await client.disconnect()
        return

    space_action = context.application.bot_data["space_action"].get(user_id)
    if space_action:
        value = (update.effective_message.text or "").strip()
        if not value:
            await update.effective_message.reply_text("Send a value.")
            return
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await get_active_or_temporary_client(context.application, account)
            kind = space_action["kind"]
            index = int(space_action["index"])
            entity = await get_owned_space(client, kind, index)
            action = space_action["action"]
            if action == "temp_invite":
                match = re.fullmatch(r"(\d{1,5})\s+(\d{1,4})", value)
                if not match:
                    raise ValueError("Use: limit hours, for example 50 24")
                usage_limit, hours = map(int, match.groups())
                if usage_limit < 1 or hours < 1:
                    raise ValueError("Limit and duration must be positive")
                invite = await client(functions.messages.ExportChatInviteRequest(
                    peer=entity,
                    expire_date=datetime.now(timezone.utc) + timedelta(hours=hours),
                    usage_limit=usage_limit,
                ))
                result = f"Temporary invite created:\n\n{getattr(invite, 'link', 'Unavailable')}"
                context.application.bot_data["space_action"].pop(user_id, None)
                await update.effective_message.reply_text(result, reply_markup=space_manage_markup(kind, index))
                return
            if action == "name":
                await client(functions.channels.EditTitleRequest(channel=entity, title=value[:128]))
            elif action == "about":
                # Telegram exposes chat/channel descriptions through messages.editChatAbout.
                await client(functions.messages.EditChatAboutRequest(peer=entity, about=value[:255]))
            elif action == "username":
                username = "" if value.lower() == "private" else value.lstrip("@").lower()
                if username and not re.fullmatch(r"[a-z][a-z0-9_]{4,31}", username):
                    raise ValueError("Invalid username")
                await client(functions.channels.UpdateUsernameRequest(channel=entity, username=username))
            context.application.bot_data["space_action"].pop(user_id, None)
            await update.effective_message.reply_text(
                f"Updated successfully.\n\n{await space_details(client, entity)}",
                reply_markup=space_manage_markup(kind, index),
            )
        except Exception as exc:
            logger.info("Could not edit owned space: %s", exc)
            await update.effective_message.reply_text(f"The connected Telegram account could not update it.\n\nReason: {str(exc)[:300]}")
        finally:
            if temporary and client:
                await client.disconnect()
        return

    space_flow = context.application.bot_data["space_creation"].get(user_id)
    if space_flow:
        value = (update.effective_message.text or "").strip()
        if space_flow.get("step") == "name":
            if not value or len(value) > 128:
                await update.effective_message.reply_text("Send a name up to 128 characters.")
                return
            space_flow["name"] = value
            space_flow["step"] = "about"
            kind = space_flow["kind"]
            await update.effective_message.reply_text(
                "Send the description, or send skip.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("Skip", callback_data=f"space_skip_about:{kind}")],
                    [InlineKeyboardButton("Cancel", callback_data="cancel")],
                ]),
            )
            return
        if space_flow.get("step") == "about":
            space_flow["about"] = "" if value.lower() == "skip" else value[:255]
            space_flow["step"] = "visibility"
            kind = space_flow["kind"]
            await update.effective_message.reply_text(
                "Choose visibility.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("Public", callback_data=f"space_visibility:{kind}:public"), InlineKeyboardButton("Private", callback_data=f"space_visibility:{kind}:private")],
                    [InlineKeyboardButton("Cancel", callback_data="cancel")],
                ]),
            )
            return
        if space_flow.get("step") == "username":
            username = value.lstrip("@").lower()
            if not re.fullmatch(r"[a-z][a-z0-9_]{4,31}", username):
                await update.effective_message.reply_text("Send a valid public username without @.")
                return
            space_flow["username"] = username
            space_flow["visibility"] = "public"
            kind = space_flow["kind"]
            await update.effective_message.reply_text(
                f"Create this public {kind}?\n\nName: {space_flow.get('name')}\nDescription: {space_flow.get('about') or '-'}\nUsername: @{username}",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("Confirm create", callback_data=f"space_confirm:{kind}:public")],
                    [InlineKeyboardButton("Back", callback_data=f"space_visibility:{kind}:public"), InlineKeyboardButton("Cancel", callback_data="cancel")],
                ]),
            )
            return

    qr_request = context.application.bot_data["qr_requests"].get(user_id)
    if qr_request == "create":
        value = (update.effective_message.text or "").strip()
        if not value:
            await update.effective_message.reply_text("Send some text or a link for the QR code.")
            return
        context.application.bot_data["qr_requests"].pop(user_id, None)
        try:
            await context.bot.send_photo(
                chat_id=user_id,
                photo=make_qr_image(value),
                caption="QR code created.",
                reply_markup=main_menu(get_account(user_id)),
            )
        except Exception as exc:
            logger.info("QR creation failed: %s", exc)
            await update.effective_message.reply_text("Could not create the QR code.", reply_markup=main_menu(get_account(user_id)))
        return

    if context.application.bot_data["send_to_requests"].get(user_id):
        username = (update.effective_message.text or "").strip().lstrip("@").lower()
        if not re.fullmatch(r"[a-zA-Z0-9_]{3,32}", username):
            await update.effective_message.reply_text("Send a valid Telegram username, for example @username.")
            return
        account = get_account(user_id)
        result = context.application.bot_data["download_results"].get(user_id)
        client = context.application.bot_data.get("account_clients", {}).get(account_key(account)) if account else None
        if not account or not client or account_settings(account).get("paused") or not result:
            context.application.bot_data["send_to_requests"].pop(user_id, None)
            await update.effective_message.reply_text("Account is not available.", reply_markup=main_menu(account))
            return
        try:
            await client.send_file(f"@{username}", result)
            Path(result).unlink(missing_ok=True)
            context.application.bot_data["download_results"].pop(user_id, None)
            context.application.bot_data["send_to_requests"].pop(user_id, None)
            await update.effective_message.reply_text(f"Sent to @{username}.", reply_markup=main_menu(account))
        except Exception as exc:
            logger.info("Send downloaded media failed: %s", exc)
            await update.effective_message.reply_text("Could not send to that username.", reply_markup=main_menu(account))
        return

    if context.application.bot_data["download_requests"].get(user_id):
        url = (update.effective_message.text or "").strip()
        if not re.match(r"^https?://", url, re.IGNORECASE):
            url = "https://" + url
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            await update.effective_message.reply_text("Send a valid media link.")
            return
        account = get_account(user_id)
        if not account:
            context.application.bot_data["download_requests"].pop(user_id, None)
            await update.effective_message.reply_text("Connect an account first.", reply_markup=main_menu())
            return
        context.application.bot_data["download_requests"].pop(user_id, None)
        progress = {"status": "starting", "percent": "0%", "speed": "-", "eta": "-"}
        status_message = await update.effective_message.reply_text("Starting download...")
        output_dir = ROOT / "downloads" / str(user_id)
        download_task = asyncio.create_task(asyncio.to_thread(download_with_ytdlp, url, str(output_dir), progress))
        try:
            while not download_task.done():
                await asyncio.sleep(2)
                try:
                    await status_message.edit_text(
                        f"Downloading... {progress.get('percent', '0%')}\nSpeed: {progress.get('speed', '-')}\nETA: {progress.get('eta', '-')}"
                    )
                except Exception:
                    pass
            result = await download_task
            context.application.bot_data["download_results"][user_id] = result
            await status_message.edit_text("Download complete. Sending it here...")
            with Path(result).open("rb") as media_file:
                await context.bot.send_document(
                    chat_id=user_id,
                    document=media_file,
                    caption="Download complete. Save the media before pressing Done or Main menu.",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("Send to user", callback_data="download_send_to"), InlineKeyboardButton("Done", callback_data="download_done")],
                        [InlineKeyboardButton("Main menu", callback_data="main")],
                    ]),
                )
        except Exception as exc:
            logger.info("Download failed: %s", exc)
            await status_message.edit_text(
                "Download failed. Check the link and make sure the media is 15 minutes or shorter.",
                reply_markup=main_menu(account),
            )
        return

    screenshot_device = context.application.bot_data["screenshot_requests"].get(user_id)
    if screenshot_device:
        url = normalize_screenshot_url(update.effective_message.text or "")
        if not url:
            await update.effective_message.reply_text("Send a valid website link.")
            return
        context.application.bot_data["screenshot_requests"].pop(user_id, None)
        await update.effective_message.reply_text("Taking screenshot...")
        try:
            image_bytes = await fetch_website_screenshot(url, screenshot_device)
            await context.bot.send_photo(
                chat_id=user_id,
                photo=image_bytes,
                caption=f"{screenshot_device.title()} screenshot\n{url}",
                reply_markup=main_menu(get_account(user_id)),
            )
        except Exception as exc:
            logger.info("Website screenshot failed: %s", exc)
            await update.effective_message.reply_text(
                "Screenshot failed. Check the website link and try again.",
                reply_markup=main_menu(get_account(user_id)),
            )
        return

    chat_request = context.application.bot_data["chat_requests"].get(user_id)
    if chat_request:
        value = (update.effective_message.text or "").strip()
        normalized = normalize_target(value).lower()
        if not (re.fullmatch(r"-?\d+", normalized) or re.fullmatch(r"[a-zA-Z0-9_]{3,64}", normalized)):
            await update.effective_message.reply_text("Send a valid chat username or numeric chat ID.")
            return
        account = get_account(user_id)
        if account:
            settings = account_settings(account)
            allowed = settings.setdefault("cache_chats", [])
            if chat_request == "add" and normalized not in allowed:
                allowed.append(normalized)
            elif chat_request == "remove":
                allowed[:] = [item for item in allowed if item.lower() != normalized]
            save_account_settings(account, cache_chats=allowed)
            context.application.bot_data["chat_requests"].pop(user_id, None)
            action = "added to" if chat_request == "add" else "removed from"
            await update.effective_message.reply_text(f"{normalized} {action} media cache allowlist.", reply_markup=main_menu(account))
        return

    exclude_feature = context.application.bot_data["exclude_requests"].get(user_id)
    if exclude_feature:
        username = (update.effective_message.text or "").strip().lstrip("@").lower()
        if not re.fullmatch(r"[a-zA-Z0-9_]{3,32}", username):
            await update.effective_message.reply_text("Send a valid Telegram username, for example @username.")
            return
        account = get_account(user_id)
        if not account:
            context.application.bot_data["exclude_requests"].pop(user_id, None)
            await update.effective_message.reply_text("No connected account.")
            return
        settings = account_settings(account)
        excluded = settings["excluded_users"].setdefault(exclude_feature, [])
        if username not in excluded:
            excluded.append(username)
            save_account_settings(account, excluded_users=settings["excluded_users"])
        context.application.bot_data["exclude_requests"].pop(user_id, None)
        await update.effective_message.reply_text(f"@{username} excluded from {exclude_feature}.", reply_markup=main_menu(account))
        return
    flow: LoginFlow | None = context.application.bot_data["flows"].get(user_id)
    if not flow:
        await update.effective_message.reply_text("Use /start to open the account menu.", reply_markup=main_menu(get_account(user_id)))
        return

    text = (update.effective_message.text or "").strip()
    accounts = load_accounts()
    try:
        # If the API-hash prompt was delivered but its reply was lost during a
        # network interruption, accept the resent hash while the flow is at phone.
        if flow.step == "phone" and re.fullmatch(r"[A-Fa-f0-9]{32}", text):
            flow.api_hash = text
            if not flow.client or not flow.client.is_connected():
                flow.client = TelegramClient(StringSession(), flow.api_id, flow.api_hash)
                await flow.client.connect()
            await update.effective_message.reply_text("Send your phone number with country code.")
            return

        if flow.step == "api_id":
            if not text.isdigit() or int(text) <= 0:
                raise ValueError("API ID must be a positive number.")
            flow.api_id = int(text)
            flow.step = "api_hash"
            await update.effective_message.reply_text("Send your Telegram API hash.")
            return

        if flow.step == "api_hash":
            if not re.fullmatch(r"[A-Za-z0-9]{20,}", text):
                raise ValueError("That API hash does not look valid. Send the hash from my.telegram.org.")
            flow.api_hash = text
            if get_account(user_id):
                await close_flow(context, user_id)
                await update.effective_message.reply_text(
                    "One account is already connected.",
                    reply_markup=main_menu(get_account(user_id)),
                )
                return
            flow.client = TelegramClient(StringSession(), flow.api_id, flow.api_hash)
            await flow.client.connect()
            flow.step = "phone"
            await update.effective_message.reply_text("Send your phone number with country code.")
            return

        if flow.step == "phone":
            if not re.fullmatch(r"\+[1-9]\d{6,14}", text.replace(" ", "")):
                raise ValueError("Send a valid phone number with +country code.")
            flow.phone = text.replace(" ", "")
            sent = await flow.client.send_code_request(flow.phone)
            flow.phone_code_hash = sent.phone_code_hash
            flow.step = "code"
            await update.effective_message.reply_text(
                "Send the code you received in your Telegram account.\n"
                "Add a space after every number.\n\n"
                "Example: 21345 → 2 1 3 4 5\n\n"
                "Failure to do this might spoil the login process."
            )
            return

        if flow.step == "code":
            if not re.fullmatch(r"[0-9 ]+", text):
                raise ValueError("Send the login code as numbers.")
            code = " ".join(text.replace(" ", ""))
            try:
                await flow.client.sign_in(phone=flow.phone, code=code, phone_code_hash=flow.phone_code_hash)
            except errors.SessionPasswordNeededError:
                flow.step = "password"
                await update.effective_message.reply_text("Send your 2FA password.")
                return
            await finish_login(update, context, flow, accounts, user_id)
            return

        if flow.step == "password":
            await flow.client.sign_in(password=text)
            await finish_login(update, context, flow, accounts, user_id)
    except errors.PhoneCodeExpiredError:
        try:
            sent = await flow.client.send_code_request(flow.phone)
            flow.phone_code_hash = sent.phone_code_hash
            flow.step = "code"
            record_action("login_code_expired", user_id)
            await update.effective_message.reply_text(
                "Code expired. A new code was sent. Send it exactly as Telegram shows it."
            )
        except Exception as exc:
            record_action("login_code_refresh_failed", user_id, error=exc.__class__.__name__)
            await update.effective_message.reply_text("Code expired. Start login again.")
    except errors.PhoneCodeInvalidError as exc:
        record_action("login_code_failed", user_id, error=exc.__class__.__name__)
        await update.effective_message.reply_text("Invalid code. Send it again.")
    except errors.PasswordHashInvalidError:
        record_action("login_password_failed", user_id)
        await update.effective_message.reply_text("Wrong 2FA password. Send it again.")
    except errors.PhoneNumberInvalidError:
        record_action("phone_failed", user_id)
        flow.step = "phone"
        await update.effective_message.reply_text("Telegram rejected that phone number. Send it again with +country code.")
    except (httpx.ConnectError, httpx.TimeoutException, ConnectionError, TimeoutError) as exc:
        logger.info("Network interruption during login for %s: %s", user_id, exc.__class__.__name__)
        record_action("login_network_error", user_id, error=exc.__class__.__name__, step=flow.step)
    except Exception as exc:
        logger.info("Login step failed for %s: %s", user_id, exc)
        record_action("login_step_failed", user_id, error=exc.__class__.__name__, step=flow.step)
        await update.effective_message.reply_text("Login step failed. Try again or press Cancel.")


async def finish_login(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    flow: LoginFlow,
    accounts: list[dict],
    owner_id: int,
) -> None:
    me = await flow.client.get_me()
    if get_account(owner_id):
        await close_flow(context, owner_id)
        await update.effective_message.reply_text("One account is already connected.", reply_markup=main_menu(get_account(owner_id)))
        return
    account = {
        "owner_id": owner_id,
        "api_id": flow.api_id,
        "api_hash": flow.api_hash,
        "phone": flow.phone,
        "telegram_user_id": me.id,
        "username": me.username or "",
        "name": " ".join(filter(None, [me.first_name, me.last_name])),
        "session": flow.client.session.save(),
        "settings": {"vvwatch": False, "anti_delete": False, "anti_edit": False},
    }
    accounts.append(account)
    persist_accounts(accounts)
    if not CONTROL_OWNER_ID and not dotenv_values(ENV_FILE).get("CONTROL_OWNER_ID"):
        save_env_value("CONTROL_OWNER_ID", str(owner_id))
    record_action(
        "account_connected",
        owner_id,
        telegram_user_id=me.id,
        api_id=flow.api_id,
        phone=f"{flow.phone[:3]}***{flow.phone[-2:]}",
    )
    try:
        await setup_account_client(flow.client, account, context.application, send_menu=True)
    except Exception as exc:
        logger.info("Account setup completed with feature setup error: %s", exc)
        record_action("account_setup_failed", owner_id, error=exc.__class__.__name__)
    key = account_key(account)
    context.application.bot_data.setdefault("account_clients", {})[key] = flow.client
    context.application.bot_data.setdefault("account_client_tasks", {})[key] = asyncio.create_task(
        flow.client.run_until_disconnected()
    )
    context.application.bot_data.setdefault("media_cache_tasks", {})[key] = asyncio.create_task(
        cleanup_media_cache(account)
    )
    await close_flow(context, owner_id, disconnect=False)
    await update.effective_message.reply_text(
        f"✅ {APP_NAME} connected {me.first_name or me.username or me.id}.\n"
        "The account session and API details are saved in .env for restarts.",
        reply_markup=main_menu(account),
    )


async def qr_media_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if context.application.bot_data["profile_requests"].get(user_id) == "photo":
        account = get_account(user_id)
        client = None
        temporary = False
        try:
            client, temporary = await profile_client(context.application, account)
            file_id = update.message.photo[-1].file_id if update.message.photo else update.message.document.file_id
            telegram_file = await context.bot.get_file(file_id)
            image_bytes = bytes(await telegram_file.download_as_bytearray())
            uploaded = await client.upload_file(BytesIO(image_bytes))
            await client(functions.photos.UploadProfilePhotoRequest(file=uploaded))
            context.application.bot_data["profile_requests"].pop(user_id, None)
            await update.effective_message.reply_text("Profile photo updated.", reply_markup=profile_menu())
        except Exception as exc:
            logger.info("Profile photo update failed: %s", exc)
            await update.effective_message.reply_text("Could not update the profile photo. Try another image.", reply_markup=profile_menu())
        finally:
            if temporary and client:
                await client.disconnect()
        return
    if not is_control_owner(user_id) or context.application.bot_data["qr_requests"].get(user_id) != "read":
        return
    context.application.bot_data["qr_requests"].pop(user_id, None)
    try:
        if update.message.photo:
            file_id = update.message.photo[-1].file_id
        elif update.message.document and (update.message.document.mime_type or "").startswith("image/"):
            file_id = update.message.document.file_id
        else:
            await update.effective_message.reply_text("Send a QR code image.")
            return
        telegram_file = await context.bot.get_file(file_id)
        image_bytes = bytes(await telegram_file.download_as_bytearray())
        value = await read_qr_image(image_bytes)
        await update.effective_message.reply_text(f"QR content:\n\n{value}", reply_markup=main_menu(get_account(user_id)))
    except Exception as exc:
        logger.info("QR reading failed: %s", exc)
        await update.effective_message.reply_text("Could not read a QR code from that image.", reply_markup=main_menu(get_account(user_id)))


async def slash_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_control_owner(user_id):
        await update.effective_message.reply_text("This control bot is private.")
        return
    command = (update.effective_message.text or "").split()[0].split("@", 1)[0].lstrip("/").lower()
    account = get_account(user_id)
    if command == "profile":
        if not account:
            await update.effective_message.reply_text("No connected account.", reply_markup=main_menu())
        else:
            client = None
            temporary = False
            try:
                client, temporary = await profile_client(context.application, account)
                await update.effective_message.reply_text(await profile_text(client, account), reply_markup=profile_menu())
            except Exception:
                await update.effective_message.reply_text("Could not load profile information.", reply_markup=main_menu(account))
            finally:
                if temporary and client:
                    await client.disconnect()
    elif command == "help":
        if account:
            await update.effective_message.reply_text(control_help_text(), reply_markup=control_help_buttons())
        else:
            await update.effective_message.reply_text("Connect an account first.", reply_markup=main_menu())
    elif command in {"screenshot", "ss"}:
        await update.effective_message.reply_text("What device type do you want to screenshot in?", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Tablet", callback_data="screenshot_device:tablet"), InlineKeyboardButton("Phone", callback_data="screenshot_device:phone")],
            [InlineKeyboardButton("Laptop", callback_data="screenshot_device:laptop")],
            [InlineKeyboardButton("Main menu", callback_data="main")],
        ]))
    elif command in {"download", "dl"}:
        context.application.bot_data["download_requests"][user_id] = True
        await update.effective_message.reply_text("Send a video or media link. Maximum length: 15 minutes.", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Cancel", callback_data="cancel"), InlineKeyboardButton("Main menu", callback_data="main")],
        ]))
    elif command in {"qr", "qrcode"}:
        await update.effective_message.reply_text("What would you like to do?", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Create QR", callback_data="qr_create"), InlineKeyboardButton("Read QR", callback_data="qr_read")],
            [InlineKeyboardButton("Main menu", callback_data="main")],
        ]))
    elif command in {"channels", "channel", "groups", "group", "manage"}:
        if not account:
            await update.effective_message.reply_text("No connected account.", reply_markup=main_menu())
            return
        await update.effective_message.reply_text("Channels and groups you own. Click to manage.", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("CHANNEL (refresh)", callback_data="space_list:channel"), InlineKeyboardButton("GROUPS (refresh)", callback_data="space_list:group")],
            [InlineKeyboardButton("Main menu", callback_data="main")],
        ]))
    elif command in {"vvwatch", "anti_delete", "antidelete", "anti_edit", "antiedit"}:
        command = {"antidelete": "anti_delete", "antiedit": "anti_edit"}.get(command, command)
        if not account:
            await update.effective_message.reply_text("No connected account.", reply_markup=main_menu())
        else:
            await update.effective_message.reply_text(control_feature_text(command, bool(account_settings(account).get(command))), reply_markup=control_feature_buttons(command, bool(account_settings(account).get(command))))
    elif command == "settings":
        if not account:
            await update.effective_message.reply_text("No connected account.", reply_markup=main_menu())
        else:
            settings = account_settings(account)
            await update.effective_message.reply_text("Settings\n\nAccount and cache controls.", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("Resume account" if settings.get("paused") else "Pause account", callback_data="resume" if settings.get("paused") else "pause")],
                [InlineKeyboardButton("Media cache", callback_data="media_cache"), InlineKeyboardButton("Delete account", callback_data="delete")],
                [InlineKeyboardButton("Main menu", callback_data="main")],
            ]))
    elif command == "runtime":
        await update.effective_message.reply_text(f"Runtime: {format_runtime(time.monotonic() - START_TIME)}", reply_markup=main_menu(account))
    elif command == "main":
        await update.effective_message.reply_text(control_account_text(account) if account else f"{APP_NAME}\n{APP_SIGNATURE}\n\nNo account connected.", reply_markup=main_menu(account))
    elif command == "ping":
        if not account:
            await update.effective_message.reply_text("No connected account.", reply_markup=main_menu())
        else:
            client = None
            temporary = False
            try:
                client, temporary = await get_active_or_temporary_client(context.application, account)
                started = time.perf_counter()
                await client.get_me()
                seconds = time.perf_counter() - started
                await client.send_message("me", f"TG Account Pilot ping! 😂\nPong! {seconds:.2f} seconds 🏓")
                await update.effective_message.reply_text("Ponged! 🏓 Check your Telegram Saved Messages.", reply_markup=main_menu(account))
            except Exception:
                await update.effective_message.reply_text("Ping failed. Try again shortly.", reply_markup=main_menu(account))
            finally:
                if temporary and client:
                    await client.disconnect()
    else:
        await update.effective_message.reply_text("Unknown command. Use /help.", reply_markup=main_menu(account))


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Unhandled bot error", exc_info=context.error)
    if isinstance(context.error, (NetworkError, TimedOut, httpx.HTTPError)):
        message = getattr(update, "effective_message", None)
        if message:
            try:
                await message.reply_text("Temporary network problem. Try again shortly.")
            except Exception:
                pass


async def post_init(application: Application) -> None:
    await start_account_clients(application)
    try:
        await application.bot.set_my_commands([
            BotCommand("start", "Open the control panel"),
            BotCommand("help", "Show available commands"),
            BotCommand("ping", "Ping the connected account"),
            BotCommand("screenshot", "Screenshot a website"),
            BotCommand("download", "Download media"),
            BotCommand("qrcode", "Create or read a QR code"),
            BotCommand("channels", "Manage owned channels and groups"),
            BotCommand("profile", "Manage the connected profile"),
            BotCommand("vvwatch", "Toggle view-once monitoring"),
            BotCommand("antidelete", "Toggle deleted-message alerts"),
            BotCommand("antiedit", "Toggle edited-message alerts"),
            BotCommand("settings", "Open account settings"),
            BotCommand("runtime", "Show bot runtime"),
        ])
    except Exception as exc:
        logger.info("Could not register bot commands: %s", exc)


def build_application() -> Application:
    token = (dotenv_values(ENV_FILE).get("BOT_TOKEN") or "").strip()
    if not token:
        raise SystemExit("Set BOT_TOKEN in .env before starting the bot.")
    app = (
        Application.builder()
        .token(token)
        .post_init(post_init)
        .post_stop(stop_account_clients)
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(30)
        .build()
    )
    app.bot_data["flows"] = {}
    app.bot_data["account_clients"] = {}
    app.bot_data["account_client_tasks"] = {}
    app.bot_data["media_cache_tasks"] = {}
    app.bot_data["cache_clearers"] = {}
    app.bot_data["exclude_requests"] = {}
    app.bot_data["chat_requests"] = {}
    app.bot_data["screenshot_requests"] = {}
    app.bot_data["download_requests"] = {}
    app.bot_data["send_to_requests"] = {}
    app.bot_data["download_results"] = {}
    app.bot_data["qr_requests"] = {}
    app.bot_data["space_creation"] = {}
    app.bot_data["space_action"] = {}
    app.bot_data["profile_requests"] = {}
    app.bot_data["space_message"] = {}
    app.bot_data["owned_spaces"] = {}
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler([
        "help", "screenshot", "ss", "download", "dl", "qr", "qrcode", "channels", "groups", "manage",
        "profile", "vvwatch", "anti_delete", "antidelete", "anti_edit", "antiedit", "settings", "ping", "runtime", "main", "channel", "group",
    ], slash_command))
    app.add_handler(CallbackQueryHandler(button))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, qr_media_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, message))
    app.add_error_handler(error_handler)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    build_application().run_polling(allowed_updates=Update.ALL_TYPES)
