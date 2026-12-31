from __future__ import annotations

import asyncio
import html
import logging
import mimetypes
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from telethon import TelegramClient
from telethon.sessions import MemorySession

from abyss_client import AbyssAPIError, AbyssClient, AbyssFolder
from config import load_config
from storage import StateStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("abyss-vercel")

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".m4v", ".ts", ".wmv"}
BOT_API_DOWNLOAD_LIMIT = 20 * 1024 * 1024  # 20 MB

app = FastAPI(title="Abyss Telegram Uploader (Vercel Webhook)")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw.isdigit() else default


def _get_max_file_bytes() -> int:
    mb = _env_int("MAX_FILE_SIZE_MB", 450)
    return max(1, mb) * 1024 * 1024


def _get_tmp_dir() -> Path:
    path = Path(os.getenv("DOWNLOAD_DIR", "/tmp/downloads"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _get_store() -> StateStore:
    state_path = Path(os.getenv("STATE_FILE", "/tmp/state.json"))
    return StateStore(state_path)


def _format_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.2f} GB"


def _sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name).strip()
    return cleaned or f"video_{uuid.uuid4().hex[:8]}.mp4"


def _bot_api_url(token: str, method: str) -> str:
    return f"https://api.telegram.org/bot{token}/{method}"


async def tg_call(
    session: aiohttp.ClientSession,
    token: str,
    method: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    async with session.post(_bot_api_url(token, method), json=payload) as resp:
        data = await resp.json(content_type=None)
        if not isinstance(data, dict) or not data.get("ok"):
            logger.warning("Telegram API %s failed: %s", method, data)
        return data if isinstance(data, dict) else {}


async def tg_send_message(
    session: aiohttp.ClientSession,
    token: str,
    chat_id: int,
    text: str,
    reply_markup: Optional[Dict[str, Any]] = None,
    reply_to_message_id: Optional[int] = None,
) -> Optional[int]:
    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    if reply_to_message_id:
        payload["reply_to_message_id"] = reply_to_message_id
    res = await tg_call(session, token, "sendMessage", payload)
    result = res.get("result") or {}
    return result.get("message_id")


async def tg_edit_message(
    session: aiohttp.ClientSession,
    token: str,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: Optional[Dict[str, Any]] = None,
) -> None:
    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    await tg_call(session, token, "editMessageText", payload)


async def tg_answer_callback(
    session: aiohttp.ClientSession,
    token: str,
    callback_query_id: str,
    text: str = "",
    show_alert: bool = False,
) -> None:
    await tg_call(
        session,
        token,
        "answerCallbackQuery",
        {
            "callback_query_id": callback_query_id,
            "text": text,
            "show_alert": show_alert,
        },
    )


def _extract_video_info(message: Dict[str, Any]) -> Optional[Tuple[str, str, int]]:
    """Returns (file_id, filename, size_bytes) if message contains a video/document video."""
    media = message.get("video")
    if isinstance(media, dict):
        file_id = media.get("file_id", "")
        filename = media.get("file_name") or f"video_{message.get('message_id', 'x')}.mp4"
        size = int(media.get("file_size") or 0)
        return (file_id, _sanitize_filename(filename), size) if file_id else None

    doc = message.get("document")
    if isinstance(doc, dict):
        mime = (doc.get("mime_type") or "").lower()
        filename = doc.get("file_name") or ""
        is_video = mime.startswith("video/") or (
            bool(filename) and Path(filename).suffix.lower() in VIDEO_EXTENSIONS
        )
        if not is_video:
            return None
        file_id = doc.get("file_id", "")
        if not filename:
            ext = mimetypes.guess_extension(mime) or ".mp4"
            filename = f"video_{message.get('message_id', 'x')}{ext}"
        size = int(doc.get("file_size") or 0)
        return (file_id, _sanitize_filename(filename), size) if file_id else None

    return None


def _build_folder_markup(
    folders: List[AbyssFolder],
    action_prefix: str,
    message_id_ref: Optional[int] = None,
    include_root: bool = True,
    include_new: bool = True,
) -> Dict[str, Any]:
    suffix = f":{message_id_ref}" if message_id_ref is not None else ""
    rows: List[List[Dict[str, str]]] = []

    if include_root:
        rows.append(
            [{"text": "🏠 Root (No Folder)", "callback_data": f"{action_prefix}:__root__{suffix}"}]
        )

    row: List[Dict[str, str]] = []
    for folder in folders[:30]:
        row.append(
            {
                "text": f"📁 {folder.name[:24]}",
                "callback_data": f"{action_prefix}:{folder.id}{suffix}",
            }
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    footer: List[Dict[str, str]] = []
    if include_new:
        footer.append({"text": "➕ New Folder", "callback_data": f"newfolder{suffix}"})
    footer.append({"text": "❌ Cancel", "callback_data": f"cancel{suffix}"})
    rows.append(footer)

    return {"inline_keyboard": rows}


async def _download_via_bot_api(
    session: aiohttp.ClientSession,
    token: str,
    file_id: str,
    dest: Path,
) -> Path:
    res = await tg_call(session, token, "getFile", {"file_id": file_id})
    file_path = (res.get("result") or {}).get("file_path")
    if not file_path:
        raise RuntimeError(f"Telegram getFile failed: {res}")

    url = f"https://api.telegram.org/file/bot{token}/{file_path}"
    async with session.get(url) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"Bot API file download failed (HTTP {resp.status})")
        with dest.open("wb") as fp:
            async for chunk in resp.content.iter_chunked(1024 * 1024):
                fp.write(chunk)
    return dest


async def _download_via_telethon(
    api_id: int,
    api_hash: str,
    bot_token: str,
    chat_id: int,
    message_id: int,
    dest: Path,
) -> Path:
    client = TelegramClient(MemorySession(), api_id, api_hash)
    await client.start(bot_token=bot_token)
    try:
        msg = await client.get_messages(chat_id, ids=message_id)
        if not msg or not msg.media:
            raise RuntimeError("Telegram message media nahi mila.")
        downloaded = await client.download_media(msg, file=str(dest))
        if not downloaded or not Path(downloaded).exists():
            raise RuntimeError("MTProto download failed.")
        return Path(downloaded)
    finally:
        await client.disconnect()


def _make_abyss_client(cfg) -> AbyssClient:
    return AbyssClient(
        api_key=cfg.abyss_api_key,
        email=cfg.abyss_email,
        password=cfg.abyss_password,
        player_base_url=cfg.abyss_player_base_url,
        api_base_url=cfg.abyss_api_base_url,
        upload_url=cfg.abyss_upload_url,
        list_folders_path=cfg.abyss_list_folders_path,
        create_folder_path=cfg.abyss_create_folder_path,
    )


async def _handle_upload(
    session: aiohttp.ClientSession,
    cfg,
    chat_id: int,
    source_message_id: int,
    status_message_id: int,
    file_id: str,
    filename: str,
    size_bytes: int,
    folder_id: Optional[str],
    folder_name: str,
) -> None:
    max_bytes = _get_max_file_bytes()
    if size_bytes > max_bytes:
        await tg_edit_message(
            session,
            cfg.telegram_bot_token,
            chat_id,
            status_message_id,
            f"⚠️ <b>File bahut badi hai Vercel ke liye!</b>\n"
            f"Size: <b>{_format_bytes(size_bytes)}</b>\n"
            f"Limit: <b>{_format_bytes(max_bytes)}</b> (Vercel /tmp limit 512 MB hai).",
        )
        return

    local_path = _get_tmp_dir() / f"{uuid.uuid4().hex[:8]}_{filename}"
    abyss = _make_abyss_client(cfg)

    try:
        mode = "Bot API" if (0 < size_bytes <= BOT_API_DOWNLOAD_LIMIT) else "MTProto"
        await tg_edit_message(
            session,
            cfg.telegram_bot_token,
            chat_id,
            status_message_id,
            f"📥 <b>Downloading via {mode}...</b>\n"
            f"File: <code>{html.escape(filename)}</code>\n"
            f"Size: <b>{_format_bytes(size_bytes)}</b>\n"
            f"Folder: <b>{html.escape(folder_name)}</b>",
        )

        if 0 < size_bytes <= BOT_API_DOWNLOAD_LIMIT:
            local_path = await _download_via_bot_api(
                session, cfg.telegram_bot_token, file_id, local_path
            )
        else:
            local_path = await _download_via_telethon(
                cfg.telegram_api_id,
                cfg.telegram_api_hash,
                cfg.telegram_bot_token,
                chat_id,
                source_message_id,
                local_path,
            )

        await tg_edit_message(
            session,
            cfg.telegram_bot_token,
            chat_id,
            status_message_id,
            f"☁️ <b>Uploading to Abyss...</b>\n"
            f"File: <code>{html.escape(filename)}</code>\n"
            f"Folder: <b>{html.escape(folder_name)}</b>",
        )

        result = await abyss.upload_video(
            file_path=local_path,
            title=filename,
            folder_id=folder_id,
        )

        await tg_edit_message(
            session,
            cfg.telegram_bot_token,
            chat_id,
            status_message_id,
            f"✅ <b>Upload Complete!</b>\n\n"
            f"🎬 <b>File:</b> <code>{html.escape(filename)}</code>\n"
            f"📁 <b>Folder:</b> {html.escape(folder_name)}\n"
            f"🆔 <b>Slug:</b> <code>{html.escape(result.slug)}</code>\n\n"
            f"🔗 <b>Embed URL:</b>\n<code>{html.escape(result.embed_url)}</code>\n\n"
            f"🧩 <b>Embed Code:</b>\n<code>{html.escape(result.embed_code)}</code>",
        )
    except Exception as exc:
        logger.exception("Vercel upload failed for %s", filename)
        await tg_edit_message(
            session,
            cfg.telegram_bot_token,
            chat_id,
            status_message_id,
            f"❌ <b>Upload Failed</b>\n"
            f"File: <code>{html.escape(filename)}</code>\n\n"
            f"<code>{html.escape(str(exc))}</code>",
        )
    finally:
        await abyss.close()
        if local_path.exists():
            try:
                local_path.unlink()
            except OSError:
                pass


@app.get("/")
async def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "service": "abyss-telegram-bot-vercel",
        "max_file_size_mb": _env_int("MAX_FILE_SIZE_MB", 450),
    }


@app.get("/api/set-webhook")
async def set_webhook(request: Request) -> JSONResponse:
    """Register your Telegram webhook pointing to this Vercel deployment."""
    cfg = load_config()
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    supplied = request.query_params.get("secret", "").strip()
    if secret and supplied != secret:
        raise HTTPException(status_code=403, detail="Invalid secret")

    base_url = str(request.base_url).rstrip("/")
    if base_url.startswith("http://") and "localhost" not in base_url:
        base_url = "https://" + base_url[len("http://") :]
    webhook_url = f"{base_url}/api/webhook"

    payload: Dict[str, Any] = {"url": webhook_url, "drop_pending_updates": False}
    if secret:
        payload["secret_token"] = secret

    async with aiohttp.ClientSession() as session:
        res = await tg_call(session, cfg.telegram_bot_token, "setWebhook", payload)
    return JSONResponse({"webhook_url": webhook_url, "telegram_response": res})


@app.post("/api/webhook")
async def telegram_webhook(request: Request) -> JSONResponse:
    cfg = load_config()
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if secret:
        header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if header_secret != secret:
            raise HTTPException(status_code=403, detail="Invalid webhook secret")

    update = await request.json()
    store = _get_store()

    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=240)
    ) as session:
        # Handle inline button clicks
        if "callback_query" in update:
            cb = update["callback_query"]
            cb_id = cb.get("id", "")
            user_id = (cb.get("from") or {}).get("id", 0)
            msg = cb.get("message") or {}
            chat_id = (msg.get("chat") or {}).get("id")
            msg_id = msg.get("message_id")
            data = cb.get("data", "")

            if cfg.allowed_user_ids and user_id not in cfg.allowed_user_ids:
                await tg_answer_callback(session, cfg.telegram_bot_token, cb_id, "Unauthorized", True)
                return JSONResponse({"ok": True})

            parts = data.split(":")
            action = parts[0]

            if action == "cancel":
                await tg_answer_callback(session, cfg.telegram_bot_token, cb_id, "Cancelled")
                if chat_id and msg_id:
                    await tg_edit_message(session, cfg.telegram_bot_token, chat_id, msg_id, "❌ Cancelled.")
                return JSONResponse({"ok": True})

            if action == "newfolder":
                await tg_answer_callback(session, cfg.telegram_bot_token, cb_id)
                if chat_id:
                    await tg_send_message(
                        session,
                        cfg.telegram_bot_token,
                        chat_id,
                        "📁 Naya folder banane ke liye command bhejo:\n<code>/newfolder FolderName</code>",
                    )
                return JSONResponse({"ok": True})

            if action == "setdef" and len(parts) >= 2:
                folder_id = parts[1]
                if folder_id == "__root__":
                    store.clear_default_folder(user_id)
                    await tg_answer_callback(session, cfg.telegram_bot_token, cb_id, "Default cleared")
                    if chat_id and msg_id:
                        await tg_edit_message(
                            session,
                            cfg.telegram_bot_token,
                            chat_id,
                            msg_id,
                            "🏠 Default folder set to <b>Root</b>.",
                        )
                else:
                    store.set_default_folder(user_id, folder_id, folder_id)
                    await tg_answer_callback(session, cfg.telegram_bot_token, cb_id, "Default saved")
                    if chat_id and msg_id:
                        await tg_edit_message(
                            session,
                            cfg.telegram_bot_token,
                            chat_id,
                            msg_id,
                            f"✅ Default folder ID saved: <code>{html.escape(folder_id)}</code>",
                        )
                return JSONResponse({"ok": True})

            if action == "pick" and len(parts) >= 3 and chat_id and msg_id:
                folder_id = parts[1]
                source_msg_id = int(parts[2]) if parts[2].isdigit() else None
                if source_msg_id is None:
                    await tg_answer_callback(session, cfg.telegram_bot_token, cb_id, "Expired", True)
                    return JSONResponse({"ok": True})

                target_id = None if folder_id == "__root__" else folder_id
                target_name = "Root" if target_id is None else target_id
                await tg_answer_callback(session, cfg.telegram_bot_token, cb_id, f"Uploading to {target_name}...")

                # Fetch original video metadata via Telethon
                client = TelegramClient(MemorySession(), cfg.telegram_api_id, cfg.telegram_api_hash)
                await client.start(bot_token=cfg.telegram_bot_token)
                try:
                    orig = await client.get_messages(chat_id, ids=source_msg_id)
                    if not orig or not orig.document:
                        await tg_edit_message(
                            session, cfg.telegram_bot_token, chat_id, msg_id, "⚠️ Video message nahi mila."
                        )
                        return JSONResponse({"ok": True})
                    filename = f"video_{source_msg_id}.mp4"
                    for attr in orig.document.attributes or []:
                        if getattr(attr, "file_name", None):
                            filename = _sanitize_filename(attr.file_name)
                            break
                    size_bytes = int(orig.document.size or 0)
                finally:
                    await client.disconnect()

                await _handle_upload(
                    session=session,
                    cfg=cfg,
                    chat_id=chat_id,
                    source_message_id=source_msg_id,
                    status_message_id=msg_id,
                    file_id="",
                    filename=filename,
                    size_bytes=size_bytes,
                    folder_id=target_id,
                    folder_name=target_name,
                )
                return JSONResponse({"ok": True})

            return JSONResponse({"ok": True})

        # Handle normal messages
        message = update.get("message") or update.get("edited_message")
        if not isinstance(message, dict):
            return JSONResponse({"ok": True})

        chat_id = (message.get("chat") or {}).get("id")
        user_id = (message.get("from") or {}).get("id", 0)
        msg_id = message.get("message_id")
        text = (message.get("text") or "").strip()

        if not chat_id:
            return JSONResponse({"ok": True})

        if cfg.allowed_user_ids and user_id not in cfg.allowed_user_ids:
            await tg_send_message(
                session, cfg.telegram_bot_token, chat_id, "⛔ Unauthorized. Yeh bot owner-locked hai."
            )
            return JSONResponse({"ok": True})

        if text.startswith("/start") or text.startswith("/help"):
            max_mb = _env_int("MAX_FILE_SIZE_MB", 450)
            default = store.get_default_folder(user_id)
            default_txt = default["name"] if default else "None (Ask every time)"
            await tg_send_message(
                session,
                cfg.telegram_bot_token,
                chat_id,
                "🎬 <b>Abyss Video Uploader (Vercel Mode)</b>\n\n"
                f"Max file size: <b>{max_mb} MB</b> (Vercel /tmp limit 512 MB).\n"
                f"Default folder: <b>{html.escape(default_txt)}</b>\n\n"
                "<b>Commands:</b>\n"
                "• /folders — Folders list & default folder\n"
                "• /newfolder Name — Naya folder create karo\n"
                "• /clearfolder — Default folder clear karo",
            )
            return JSONResponse({"ok": True})

        if text.startswith("/clearfolder"):
            store.clear_default_folder(user_id)
            await tg_send_message(session, cfg.telegram_bot_token, chat_id, "✅ Default folder clear ho gaya.")
            return JSONResponse({"ok": True})

        if text.startswith("/newfolder"):
            name = text[len("/newfolder") :].strip()
            if not name:
                await tg_send_message(
                    session,
                    cfg.telegram_bot_token,
                    chat_id,
                    "📁 Usage: <code>/newfolder FolderName</code>",
                )
                return JSONResponse({"ok": True})
            abyss = _make_abyss_client(cfg)
            try:
                folder = await abyss.create_folder(name)
                await tg_send_message(
                    session,
                    cfg.telegram_bot_token,
                    chat_id,
                    f"✅ Folder ban gaya!\n📁 <b>{html.escape(folder.name)}</b>\n🆔 <code>{html.escape(folder.id)}</code>",
                    reply_markup={
                        "inline_keyboard": [
                            [{"text": "⭐ Set as Default", "callback_data": f"setdef:{folder.id}"}]
                        ]
                    },
                )
            except AbyssAPIError as exc:
                await tg_send_message(
                    session,
                    cfg.telegram_bot_token,
                    chat_id,
                    f"❌ Folder create failed:\n<code>{html.escape(str(exc))}</code>",
                )
            finally:
                await abyss.close()
            return JSONResponse({"ok": True})

        if text.startswith("/folders"):
            abyss = _make_abyss_client(cfg)
            try:
                folders = await abyss.list_folders()
                markup = _build_folder_markup(folders, action_prefix="setdef")
                await tg_send_message(
                    session,
                    cfg.telegram_bot_token,
                    chat_id,
                    f"📂 <b>Abyss Folders ({len(folders)})</b>\nDefault folder select karo:",
                    reply_markup=markup,
                )
            except AbyssAPIError as exc:
                await tg_send_message(
                    session,
                    cfg.telegram_bot_token,
                    chat_id,
                    f"⚠️ Folders load nahi ho paye:\n<code>{html.escape(str(exc))}</code>",
                )
            finally:
                await abyss.close()
            return JSONResponse({"ok": True})

        video_info = _extract_video_info(message)
        if not video_info or not msg_id:
            return JSONResponse({"ok": True})

        file_id, filename, size_bytes = video_info
        max_bytes = _get_max_file_bytes()
        if size_bytes > max_bytes:
            await tg_send_message(
                session,
                cfg.telegram_bot_token,
                chat_id,
                f"⚠️ <b>{html.escape(filename)}</b> ({_format_bytes(size_bytes)}) Vercel limit "
                f"<b>{_format_bytes(max_bytes)}</b> se badi hai.",
                reply_to_message_id=msg_id,
            )
            return JSONResponse({"ok": True})

        default = store.get_default_folder(user_id)
        if default and not cfg.ask_folder_on_upload:
            status_id = await tg_send_message(
                session,
                cfg.telegram_bot_token,
                chat_id,
                f"⏳ Starting upload: <b>{html.escape(filename)}</b>...",
                reply_to_message_id=msg_id,
            )
            if status_id:
                await _handle_upload(
                    session,
                    cfg,
                    chat_id,
                    msg_id,
                    status_id,
                    file_id,
                    filename,
                    size_bytes,
                    default["id"],
                    default["name"],
                )
            return JSONResponse({"ok": True})

        abyss = _make_abyss_client(cfg)
        folders: List[AbyssFolder] = []
        warning = ""
        try:
            folders = await abyss.list_folders()
        except AbyssAPIError as exc:
            warning = f"\n⚠️ <i>Folder list load nahi hui: {html.escape(str(exc)[:140])}</i>"
        finally:
            await abyss.close()

        markup = _build_folder_markup(folders, action_prefix="pick", message_id_ref=msg_id)
        if default:
            markup["inline_keyboard"].insert(
                0,
                [
                    {
                        "text": f"⚡ Default: {default['name'][:22]}",
                        "callback_data": f"pick:{default['id']}:{msg_id}",
                    }
                ],
            )

        await tg_send_message(
            session,
            cfg.telegram_bot_token,
            chat_id,
            f"🎬 <b>{html.escape(filename)}</b>\n"
            f"📦 Size: <b>{_format_bytes(size_bytes)}</b>\n\n"
            f"Kis folder me upload karoon?{warning}",
            reply_markup=markup,
            reply_to_message_id=msg_id,
        )

    return JSONResponse({"ok": True})
