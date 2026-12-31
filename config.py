from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Set

from dotenv import load_dotenv

load_dotenv()


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_user_ids(value: str | None) -> Set[int]:
    ids: Set[int] = set()
    if not value:
        return ids
    for part in value.split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


@dataclass(frozen=True)
class Config:
    telegram_api_id: int
    telegram_api_hash: str
    telegram_bot_token: str
    allowed_user_ids: Set[int]

    abyss_api_key: str
    abyss_email: str
    abyss_password: str
    abyss_player_base_url: str
    abyss_api_base_url: str
    abyss_upload_url: str
    abyss_list_folders_path: str
    abyss_create_folder_path: str

    download_dir: Path
    state_file: Path
    ask_folder_on_upload: bool


def load_config() -> Config:
    api_id_raw = os.getenv("TELEGRAM_API_ID", "").strip()
    if not api_id_raw.isdigit():
        raise ValueError("TELEGRAM_API_ID missing or invalid in .env")

    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    abyss_api_key = os.getenv("ABYSS_API_KEY", "").strip()

    if not api_hash:
        raise ValueError("TELEGRAM_API_HASH missing in .env")
    if not bot_token:
        raise ValueError("TELEGRAM_BOT_TOKEN missing in .env")
    if not abyss_api_key:
        raise ValueError("ABYSS_API_KEY missing in .env")

    is_vercel = bool(os.getenv("VERCEL"))
    default_dl = "/tmp/downloads" if is_vercel else "./downloads"
    default_state = "/tmp/state.json" if is_vercel else "./state.json"

    download_dir = Path(os.getenv("DOWNLOAD_DIR", default_dl)).resolve()
    try:
        download_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        download_dir = Path("/tmp/downloads")
        download_dir.mkdir(parents=True, exist_ok=True)

    state_file = Path(os.getenv("STATE_FILE", default_state)).resolve()

    return Config(
        telegram_api_id=int(api_id_raw),
        telegram_api_hash=api_hash,
        telegram_bot_token=bot_token,
        allowed_user_ids=_parse_user_ids(os.getenv("ALLOWED_USER_IDS")),
        abyss_api_key=abyss_api_key,
        abyss_email=os.getenv("ABYSS_EMAIL", "").strip(),
        abyss_password=os.getenv("ABYSS_PASSWORD", "").strip(),
        abyss_player_base_url=os.getenv(
            "ABYSS_PLAYER_BASE_URL", "https://player.abyssplayer.com"
        ).rstrip("/"),
        abyss_api_base_url=os.getenv(
            "ABYSS_API_BASE_URL", "https://api.abyss.to"
        ).rstrip("/"),
        abyss_upload_url=os.getenv("ABYSS_UPLOAD_URL", "https://up.hydrax.net").rstrip(
            "/"
        ),
        abyss_list_folders_path=os.getenv(
            "ABYSS_LIST_FOLDERS_PATH", "/v1/folders/list"
        ),
        abyss_create_folder_path=os.getenv("ABYSS_CREATE_FOLDER_PATH", "/v1/folders"),
        download_dir=download_dir,
        state_file=state_file,
        ask_folder_on_upload=_parse_bool(os.getenv("ASK_FOLDER_ON_UPLOAD"), True),
    )
