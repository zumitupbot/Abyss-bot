from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiohttp

ProgressCallback = Callable[[int, int], Awaitable[None]]


class AbyssAPIError(RuntimeError):
    """Raised when an Abyss.to API request fails."""


@dataclass(frozen=True)
class AbyssFolder:
    id: str
    name: str
    parent_id: Optional[str] = None


@dataclass(frozen=True)
class UploadResult:
    slug: str
    embed_url: str
    embed_code: str
    raw: Dict[str, Any]


class _ProgressFileReader:
    """Async chunked reader that reports upload progress without loading 2 GB into RAM."""

    def __init__(
        self,
        path: Path,
        progress_cb: Optional[ProgressCallback] = None,
        chunk_size: int = 1024 * 1024,
    ) -> None:
        self.path = path
        self.total_size = path.stat().st_size
        self.sent = 0
        self.progress_cb = progress_cb
        self.chunk_size = chunk_size
        self._fp = path.open("rb")

    def read(self, size: int = -1) -> bytes:
        chunk = self._fp.read(self.chunk_size if size in (-1, None) else size)
        if chunk:
            self.sent += len(chunk)
        return chunk

    async def iter_chunks(self):
        while True:
            chunk = self._fp.read(self.chunk_size)
            if not chunk:
                break
            self.sent += len(chunk)
            if self.progress_cb:
                await self.progress_cb(self.sent, self.total_size)
            yield chunk
            await asyncio.sleep(0)

    def close(self) -> None:
        if not self._fp.closed:
            self._fp.close()

    def __enter__(self) -> "_ProgressFileReader":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class AbyssClient:
    """
    Async client wrapper for Abyss.to (HydraX).

    NOTE: Exact endpoint paths / payload field names on Abyss.to vary by account
    API docs inside dash.abyss.to. All endpoint URLs and paths are configurable
    via .env and isolated in the three methods below (`list_folders`,
    `create_folder`, `upload_video`) so you can match them 1:1 with your
    dashboard API documentation.
    """

    def __init__(
        self,
        api_key: str,
        player_base_url: str = "https://player.abyssplayer.com",
        api_base_url: str = "https://api.abyss.to",
        upload_url: str = "https://up.hydrax.net",
        list_folders_path: str = "/folders",
        create_folder_path: str = "/folders",
    ) -> None:
        self.api_key = api_key
        self.player_base_url = player_base_url.rstrip("/")
        self.api_base_url = api_base_url.rstrip("/")
        self.upload_url = upload_url.rstrip("/")
        self.list_folders_path = "/" + list_folders_path.lstrip("/")
        self.create_folder_path = "/" + create_folder_path.lstrip("/")
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # Generous timeout for 2 GB uploads
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=60, sock_read=300)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    def _auth_headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }

    def build_embed_url(self, slug: str) -> str:
        return f"{self.player_base_url}/{slug}"

    def build_embed_code(self, slug: str, width: int = 640, height: int = 360) -> str:
        url = self.build_embed_url(slug)
        return (
            f'<iframe width="{width}" height="{height}" src="{url}" '
            f'frameborder="0" scrolling="0" allowfullscreen></iframe>'
        )

    async def list_folders(self) -> List[AbyssFolder]:
        session = await self._get_session()
        url = f"{self.api_base_url}{self.list_folders_path}"
        params = {"key": self.api_key}

        try:
            async with session.get(
                url, headers=self._auth_headers(), params=params
            ) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise AbyssAPIError(
                        f"Failed to list folders (HTTP {resp.status}): {text[:400]}"
                    )
                data = await resp.json(content_type=None)
        except AbyssAPIError:
            raise
        except Exception as exc:
            raise AbyssAPIError(f"Could not list folders from {url}: {exc}") from exc

        items: Any = data
        if isinstance(data, dict):
            for key in ("folders", "data", "result", "items"):
                if isinstance(data.get(key), list):
                    items = data[key]
                    break

        if not isinstance(items, list):
            raise AbyssAPIError(f"Unexpected folders response format: {data}")

        folders: List[AbyssFolder] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            folder_id = item.get("id") or item.get("folder_id") or item.get("slug")
            name = item.get("name") or item.get("title") or str(folder_id)
            parent_id = item.get("parent_id") or item.get("parentId")
            if folder_id is not None:
                folders.append(
                    AbyssFolder(
                        id=str(folder_id),
                        name=str(name),
                        parent_id=str(parent_id) if parent_id is not None else None,
                    )
                )
        return folders

    async def create_folder(
        self, name: str, parent_id: Optional[str] = None
    ) -> AbyssFolder:
        session = await self._get_session()
        url = f"{self.api_base_url}{self.create_folder_path}"
        payload: Dict[str, Any] = {"name": name, "key": self.api_key}
        if parent_id:
            payload["parent_id"] = parent_id

        try:
            async with session.post(
                url, headers=self._auth_headers(), json=payload
            ) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise AbyssAPIError(
                        f"Failed to create folder (HTTP {resp.status}): {text[:400]}"
                    )
                data = await resp.json(content_type=None)
        except AbyssAPIError:
            raise
        except Exception as exc:
            raise AbyssAPIError(f"Could not create folder at {url}: {exc}") from exc

        obj = data
        if isinstance(data, dict):
            for key in ("folder", "data", "result"):
                if isinstance(data.get(key), dict):
                    obj = data[key]
                    break

        folder_id = (
            obj.get("id") or obj.get("folder_id") or obj.get("slug")
            if isinstance(obj, dict)
            else None
        )
        folder_name = (
            obj.get("name") or obj.get("title") or name
            if isinstance(obj, dict)
            else name
        )

        if not folder_id:
            raise AbyssAPIError(f"Folder created but ID missing in response: {data}")

        return AbyssFolder(id=str(folder_id), name=str(folder_name), parent_id=parent_id)

    async def upload_video(
        self,
        file_path: Path,
        title: Optional[str] = None,
        folder_id: Optional[str] = None,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> UploadResult:
        if not file_path.exists():
            raise FileNotFoundError(f"Video file not found: {file_path}")

        session = await self._get_session()
        # Common HydraX/Abyss upload format: https://up.hydrax.net/{api_key}
        upload_endpoint = f"{self.upload_url}/{self.api_key}"

        with _ProgressFileReader(file_path, progress_cb=progress_cb) as reader:
            form = aiohttp.FormData()
            if title:
                form.add_field("name", title)
            if folder_id:
                form.add_field("folder_id", str(folder_id))
            form.add_field(
                "file",
                reader.iter_chunks(),
                filename=file_path.name,
                content_type="application/octet-stream",
            )

            try:
                async with session.post(upload_endpoint, data=form) as resp:
                    text = await resp.text()
                    if resp.status >= 400:
                        raise AbyssAPIError(
                            f"Upload failed (HTTP {resp.status}): {text[:400]}"
                        )
                    data = await resp.json(content_type=None)
            except AbyssAPIError:
                raise
            except Exception as exc:
                raise AbyssAPIError(f"Upload request error: {exc}") from exc

        slug = None
        if isinstance(data, dict):
            slug = data.get("slug") or data.get("id") or data.get("code")
            if not slug and isinstance(data.get("data"), dict):
                nested = data["data"]
                slug = nested.get("slug") or nested.get("id") or nested.get("code")

        if not slug:
            raise AbyssAPIError(f"Upload succeeded but slug missing in response: {data}")

        slug_str = str(slug)
        return UploadResult(
            slug=slug_str,
            embed_url=self.build_embed_url(slug_str),
            embed_code=self.build_embed_code(slug_str),
            raw=data if isinstance(data, dict) else {"response": data},
        )
