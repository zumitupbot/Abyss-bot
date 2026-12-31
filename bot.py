from __future__ import annotations

import asyncio
import html
import logging
import mimetypes
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from telethon import Button, TelegramClient, events
from telethon.tl.types import DocumentAttributeFilename, Message

from abyss_client import AbyssAPIError, AbyssClient, AbyssFolder
from config import Config, load_config
from storage import StateStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("abyss-bot")

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".m4v", ".ts", ".wmv"}


@dataclass
class PendingUpload:
    token: str
    user_id: int
    message: Message
    filename: str
    size_bytes: int


def format_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.2f} TB"


def progress_bar(done: int, total: int, width: int = 12) -> str:
    if total <= 0:
        return "░" * width
    ratio = max(0.0, min(1.0, done / total))
    filled = int(round(ratio * width))
    return "█" * filled + "░" * (width - filled)


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name).strip()
    return cleaned or f"video_{uuid.uuid4().hex[:8]}.mp4"


def extract_video_meta(message: Message) -> Optional[Tuple[str, int]]:
    """Return (filename, size_bytes) if message contains a video or video document."""
    if not message.media or not getattr(message, "document", None):
        return None

    doc = message.document
    mime = (doc.mime_type or "").lower()
    filename = None

    for attr in doc.attributes or []:
        if isinstance(attr, DocumentAttributeFilename) and attr.file_name:
            filename = attr.file_name
            break

    is_video = mime.startswith("video/") or bool(message.video)
    if not is_video and filename:
        is_video = Path(filename).suffix.lower() in VIDEO_EXTENSIONS

    if not is_video:
        return None

    if not filename:
        ext = mimetypes.guess_extension(mime) or ".mp4"
        filename = f"telegram_video_{message.id}{ext}"

    return sanitize_filename(filename), int(doc.size or 0)


class ProgressEditor:
    """Throttles Telegram message edits to avoid FloodWait during big transfers."""

    def __init__(self, status_msg: Message, interval: float = 3.0) -> None:
        self.status_msg = status_msg
        self.interval = interval
        self.last_edit = 0.0
        self.last_text = ""

    async def update(self, text: str, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self.last_edit) < self.interval:
            return
        if text == self.last_text:
            return
        try:
            await self.status_msg.edit(text, parse_mode="html")
            self.last_edit = now
            self.last_text = text
        except Exception as exc:
            logger.debug("Skipped progress edit: %s", exc)


class AbyssTelegramBot:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.store = StateStore(config.state_file)
        self.abyss = AbyssClient(
            api_key=config.abyss_api_key,
            email=config.abyss_email,
            password=config.abyss_password,
            player_base_url=config.abyss_player_base_url,
            api_base_url=config.abyss_api_base_url,
            upload_url=config.abyss_upload_url,
            list_folders_path=config.abyss_list_folders_path,
            create_folder_path=config.abyss_create_folder_path,
        )
        self.client = TelegramClient(
            "abyss_bot_session",
            config.telegram_api_id,
            config.telegram_api_hash,
        )

        # In-memory state for interactive flows
        self.pending_uploads: Dict[str, PendingUpload] = {}
        self.awaiting_folder_name: Dict[int, Optional[str]] = {}  # user_id -> pending upload token or None
        self.folder_cache: Dict[str, AbyssFolder] = {}
        self.upload_semaphore = asyncio.Semaphore(1)

    def _is_allowed(self, user_id: int) -> bool:
        if not self.config.allowed_user_ids:
            return True
        return user_id in self.config.allowed_user_ids

    async def _guard(self, event) -> bool:
        uid = event.sender_id
        if uid is None or not self._is_allowed(uid):
            await event.respond("⛔ Unauthorized. Yeh bot sirf owner ke liye locked hai.")
            return False
        return True

    async def _refresh_folders(self) -> List[AbyssFolder]:
        folders = await self.abyss.list_folders()
        self.folder_cache = {f.id: f for f in folders}
        return folders

    def _build_folder_keyboard(
        self,
        folders: List[AbyssFolder],
        action_prefix: str,
        include_root: bool = True,
        include_new: bool = True,
        extra_token: str = "",
    ) -> List[List[Button]]:
        suffix = f":{extra_token}" if extra_token else ""
        buttons: List[List[Button]] = []

        if include_root:
            buttons.append(
                [Button.inline("🏠 Root (No Folder)", f"{action_prefix}:__root__{suffix}")]
            )

        row: List[Button] = []
        for folder in folders[:30]:
            label = f"📁 {folder.name[:24]}"
            row.append(Button.inline(label, f"{action_prefix}:{folder.id}{suffix}"))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

        footer: List[Button] = []
        if include_new:
            footer.append(Button.inline("➕ New Folder", f"newfolder{suffix}"))
        footer.append(Button.inline("❌ Cancel", f"cancel{suffix}"))
        buttons.append(footer)
        return buttons

    def register_handlers(self) -> None:
        @self.client.on(events.NewMessage(pattern=r"^/start$"))
        async def on_start(event):
            if not await self._guard(event):
                return
            default = self.store.get_default_folder(event.sender_id)
            default_label = (
                f"📁 <b>{html.escape(default['name'])}</b>"
                if default
                else "Not set (har upload par puchunga)"
            )
            text = (
                "🎬 <b>Abyss Video Uploader Bot</b>\n\n"
                "Bas mujhe koi bhi video (up to <b>2 GB</b>) bhej do — main usse Abyss par "
                "upload karke direct <b>Embed URL</b> aur <b>iframe code</b> de dunga.\n\n"
                f"<b>Default Folder:</b> {default_label}\n\n"
                "<b>Commands:</b>\n"
                "• /folders — Folders dekho aur default folder set karo\n"
                "• /newfolder — Naya folder create karo\n"
                "• /clearfolder — Default folder hatao\n"
                "• /help — Help dekho"
            )
            await event.respond(text, parse_mode="html")

        @self.client.on(events.NewMessage(pattern=r"^/help$"))
        async def on_help(event):
            if not await self._guard(event):
                return
            text = (
                "📖 <b>Kaise use karein:</b>\n"
                "1. Koi bhi video (normal video ya document, up to 2 GB) forward ya upload karo.\n"
                "2. Agar default folder set nahi hai, to folder select karne ke buttons aayenge.\n"
                "3. Naya folder chahiye to <b>➕ New Folder</b> button dabao ya <code>/newfolder Name</code> likho.\n"
                "4. Upload complete hone par direct player link milega:\n"
                f"<code>{html.escape(self.config.abyss_player_base_url)}/SLUG</code>"
            )
            await event.respond(text, parse_mode="html")

        @self.client.on(events.NewMessage(pattern=r"^/folders$"))
        async def on_folders(event):
            if not await self._guard(event):
                return
            msg = await event.respond("⏳ Abyss se folders fetch kar raha hoon...")
            try:
                folders = await self._refresh_folders()
            except AbyssAPIError as exc:
                await msg.edit(
                    f"⚠️ <b>Folders load nahi ho paye:</b>\n<code>{html.escape(str(exc))}</code>\n\n"
                    "Check karo ki <code>ABYSS_API_BASE_URL</code> aur "
                    "<code>ABYSS_LIST_FOLDERS_PATH</code> sahi set hain.",
                    parse_mode="html",
                )
                return

            default = self.store.get_default_folder(event.sender_id)
            default_txt = default["name"] if default else "None (Ask every time)"
            buttons = self._build_folder_keyboard(
                folders, action_prefix="setdef", include_root=True, include_new=True
            )
            await msg.edit(
                f"📂 <b>Abyss Folders ({len(folders)})</b>\n"
                f"Current Default: <b>{html.escape(default_txt)}</b>\n\n"
                "Kisi folder par click karke usse <b>Default Upload Folder</b> set karo:",
                buttons=buttons,
                parse_mode="html",
            )

        @self.client.on(events.NewMessage(pattern=r"^/clearfolder$"))
        async def on_clearfolder(event):
            if not await self._guard(event):
                return
            self.store.clear_default_folder(event.sender_id)
            await event.respond(
                "✅ Default folder clear ho gaya. Ab har upload par main folder puchunga."
            )

        @self.client.on(events.NewMessage(pattern=r"^/newfolder(?:\s+(.+))?$"))
        async def on_newfolder(event):
            if not await self._guard(event):
                return
            name = (event.pattern_match.group(1) or "").strip()
            if not name:
                self.awaiting_folder_name[event.sender_id] = None
                await event.respond("📁 Naye folder ka naam bhejo (cancel ke liye /cancel likho):")
                return
            await self._handle_create_folder(event, name, pending_token=None)

        @self.client.on(events.NewMessage(pattern=r"^/cancel$"))
        async def on_cancel(event):
            if not await self._guard(event):
                return
            self.awaiting_folder_name.pop(event.sender_id, None)
            await event.respond("✅ Action cancel kar diya.")

        @self.client.on(events.CallbackQuery)
        async def on_callback(event):
            if not await self._guard(event):
                return
            data = event.data.decode("utf-8", errors="ignore")
            parts = data.split(":")
            action = parts[0]

            if action == "cancel":
                token = parts[1] if len(parts) > 1 else ""
                if token:
                    self.pending_uploads.pop(token, None)
                self.awaiting_folder_name.pop(event.sender_id, None)
                await event.edit("❌ Cancelled.")
                return

            if action == "newfolder":
                token = parts[1] if len(parts) > 1 else None
                self.awaiting_folder_name[event.sender_id] = token
                await event.answer()
                await event.respond(
                    "📁 Naye folder ka naam bhejo (cancel ke liye /cancel likho):"
                )
                return

            if action == "setdef" and len(parts) >= 2:
                folder_id = parts[1]
                if folder_id == "__root__":
                    self.store.clear_default_folder(event.sender_id)
                    await event.answer("Default cleared!")
                    await event.edit(
                        "🏠 Default folder set to <b>Root</b> (har upload par root/ask behavior).",
                        parse_mode="html",
                    )
                    return

                folder = self.folder_cache.get(folder_id)
                folder_name = folder.name if folder else folder_id
                self.store.set_default_folder(event.sender_id, folder_id, folder_name)
                await event.answer(f"Default: {folder_name}")
                await event.edit(
                    f"✅ Default upload folder set ho gaya: <b>{html.escape(folder_name)}</b>",
                    parse_mode="html",
                )
                return

            if action == "pick" and len(parts) >= 3:
                folder_id = parts[1]
                token = parts[2]
                pending = self.pending_uploads.pop(token, None)
                if not pending:
                    await event.answer("Yeh request expire ho gayi hai.", alert=True)
                    return

                target_id: Optional[str] = None if folder_id == "__root__" else folder_id
                target_name = (
                    "Root"
                    if target_id is None
                    else (
                        self.folder_cache[target_id].name
                        if target_id in self.folder_cache
                        else target_id
                    )
                )
                await event.answer(f"Uploading to {target_name}...")
                status_msg = await event.get_message()
                asyncio.create_task(
                    self._process_upload(pending, target_id, target_name, status_msg)
                )
                return

        @self.client.on(events.NewMessage)
        async def on_message(event):
            text = (event.raw_text or "").strip()
            if text.startswith("/"):
                return
            if not self._is_allowed(event.sender_id or 0):
                return

            # 1) Check if user is replying with a new folder name
            if event.sender_id in self.awaiting_folder_name and text and not event.media:
                pending_token = self.awaiting_folder_name.pop(event.sender_id)
                await self._handle_create_folder(event, text, pending_token=pending_token)
                return

            # 2) Check if message contains a video
            meta = extract_video_meta(event.message)
            if not meta:
                return

            filename, size_bytes = meta
            default = self.store.get_default_folder(event.sender_id)

            token = uuid.uuid4().hex[:8]
            pending = PendingUpload(
                token=token,
                user_id=event.sender_id,
                message=event.message,
                filename=filename,
                size_bytes=size_bytes,
            )

            if default and not self.config.ask_folder_on_upload:
                status_msg = await event.respond(
                    f"📥 Queue me add kiya: <b>{html.escape(filename)}</b> ({format_bytes(size_bytes)})\n"
                    f"Folder: <b>{html.escape(default['name'])}</b>",
                    parse_mode="html",
                )
                asyncio.create_task(
                    self._process_upload(
                        pending, default["id"], default["name"], status_msg
                    )
                )
                return

            # If default is set, still show quick picker with default first — or auto upload
            self.pending_uploads[token] = pending
            status_msg = await event.respond(
                f"🎬 Video mila: <b>{html.escape(filename)}</b> ({format_bytes(size_bytes)})\n"
                "⏳ Folders load kar raha hoon...",
                parse_mode="html",
            )

            folders: List[AbyssFolder] = []
            warning_line = ""
            try:
                folders = await self._refresh_folders()
            except AbyssAPIError as exc:
                warning_line = (
                    f"\n⚠️ <i>Folder list load nahi hui: {html.escape(str(exc)[:140])}</i>"
                )

            buttons = self._build_folder_keyboard(
                folders,
                action_prefix="pick",
                include_root=True,
                include_new=True,
                extra_token=token,
            )
            if default:
                buttons.insert(
                    0,
                    [
                        Button.inline(
                            f"⚡ Default: {default['name'][:22]}",
                            f"pick:{default['id']}:{token}",
                        )
                    ],
                )

            await status_msg.edit(
                f"🎬 <b>{html.escape(filename)}</b>\n"
                f"📦 Size: <b>{format_bytes(size_bytes)}</b>\n\n"
                f"Kis folder me upload karoon?{warning_line}",
                buttons=buttons,
                parse_mode="html",
            )

    async def _handle_create_folder(
        self, event, name: str, pending_token: Optional[str]
    ) -> None:
        msg = await event.respond(f"⏳ Folder create kar raha hoon: <b>{html.escape(name)}</b>...", parse_mode="html")
        try:
            folder = await self.abyss.create_folder(name)
            self.folder_cache[folder.id] = folder
        except AbyssAPIError as exc:
            await msg.edit(
                f"❌ <b>Folder create failed:</b>\n<code>{html.escape(str(exc))}</code>",
                parse_mode="html",
            )
            return

        if pending_token and pending_token in self.pending_uploads:
            pending = self.pending_uploads.pop(pending_token)
            await msg.edit(
                f"✅ Folder ban gaya: <b>{html.escape(folder.name)}</b>\n"
                "Ab video isme upload kar raha hoon...",
                parse_mode="html",
            )
            asyncio.create_task(
                self._process_upload(pending, folder.id, folder.name, msg)
            )
        else:
            await msg.edit(
                f"✅ Folder ban gaya!\n"
                f"📁 Name: <b>{html.escape(folder.name)}</b>\n"
                f"🆔 ID: <code>{html.escape(folder.id)}</code>",
                buttons=[
                    [Button.inline("⭐ Set as Default", f"setdef:{folder.id}")],
                ],
                parse_mode="html",
            )

    async def _process_upload(
        self,
        pending: PendingUpload,
        folder_id: Optional[str],
        folder_name: str,
        status_msg: Message,
    ) -> None:
        async with self.upload_semaphore:
            editor = ProgressEditor(status_msg, interval=3.0)
            local_path = self.config.download_dir / f"{pending.token}_{pending.filename}"
            start_time = time.monotonic()

            try:
                # 1) Download from Telegram (supports up to 2 GB via MTProto)
                await editor.update(
                    f"📥 <b>Downloading from Telegram...</b>\n"
                    f"File: <code>{html.escape(pending.filename)}</code>\n"
                    f"Folder: <b>{html.escape(folder_name)}</b>\n"
                    f"Size: {format_bytes(pending.size_bytes)}",
                    force=True,
                )

                async def dl_progress(received: int, total: int) -> None:
                    pct = (received / total * 100) if total else 0
                    elapsed = max(time.monotonic() - start_time, 0.1)
                    speed = received / elapsed
                    await editor.update(
                        f"📥 <b>Downloading from Telegram...</b>\n"
                        f"<code>{progress_bar(received, total)}</code> <b>{pct:.1f}%</b>\n"
                        f"{format_bytes(received)} / {format_bytes(total)} ({format_bytes(int(speed))}/s)"
                    )

                downloaded = await self.client.download_media(
                    pending.message,
                    file=str(local_path),
                    progress_callback=dl_progress,
                )
                if not downloaded or not Path(downloaded).exists():
                    raise RuntimeError("Telegram se video download nahi ho payi.")
                local_path = Path(downloaded)

                # 2) Stream-upload to Abyss.to
                upload_start = time.monotonic()
                await editor.update(
                    f"☁️ <b>Uploading to Abyss...</b>\n"
                    f"File: <code>{html.escape(pending.filename)}</code>\n"
                    f"Folder: <b>{html.escape(folder_name)}</b>",
                    force=True,
                )

                async def ul_progress(sent: int, total: int) -> None:
                    pct = (sent / total * 100) if total else 0
                    elapsed = max(time.monotonic() - upload_start, 0.1)
                    speed = sent / elapsed
                    await editor.update(
                        f"☁️ <b>Uploading to Abyss...</b>\n"
                        f"<code>{progress_bar(sent, total)}</code> <b>{pct:.1f}%</b>\n"
                        f"{format_bytes(sent)} / {format_bytes(total)} ({format_bytes(int(speed))}/s)"
                    )

                result = await self.abyss.upload_video(
                    file_path=local_path,
                    title=pending.filename,
                    folder_id=folder_id,
                    progress_cb=ul_progress,
                )

                embed_url_escaped = html.escape(result.embed_url)
                embed_code_escaped = html.escape(result.embed_code)

                await editor.update(
                    f"✅ <b>Upload Complete!</b>\n\n"
                    f"🎬 <b>File:</b> <code>{html.escape(pending.filename)}</code>\n"
                    f"📁 <b>Folder:</b> {html.escape(folder_name)}\n"
                    f"🆔 <b>Slug:</b> <code>{html.escape(result.slug)}</code>\n\n"
                    f"🔗 <b>Embed URL:</b>\n<code>{embed_url_escaped}</code>\n\n"
                    f"🧩 <b>Embed Code:</b>\n<code>{embed_code_escaped}</code>",
                    force=True,
                )
            except Exception as exc:
                logger.exception("Upload failed for %s", pending.filename)
                await editor.update(
                    f"❌ <b>Upload Failed</b>\n"
                    f"File: <code>{html.escape(pending.filename)}</code>\n\n"
                    f"<code>{html.escape(str(exc))}</code>",
                    force=True,
                )
            finally:
                if local_path.exists():
                    try:
                        local_path.unlink()
                    except OSError as err:
                        logger.warning("Failed to delete temp file %s: %s", local_path, err)

    async def run(self) -> None:
        self.register_handlers()
        await self.client.start(bot_token=self.config.telegram_bot_token)
        me = await self.client.get_me()
        logger.info("Bot running as @%s (id=%s)", me.username, me.id)
        try:
            await self.client.run_until_disconnected()
        finally:
            await self.abyss.close()


def main() -> None:
    config = load_config()
    bot = AbyssTelegramBot(config)
    asyncio.run(bot.run())


if __name__ == "__main__":
    main()
