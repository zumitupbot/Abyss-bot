from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional


class StateStore:
    """Lightweight JSON store for per-user default folder settings."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._data: Dict[str, Any] = {"users": {}}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data = raw
                self._data.setdefault("users", {})
        except Exception:
            self._data = {"users": {}}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def get_default_folder(self, user_id: int) -> Optional[Dict[str, str]]:
        user = self._data["users"].get(str(user_id), {})
        folder = user.get("default_folder")
        if isinstance(folder, dict) and folder.get("id") is not None:
            return {"id": str(folder["id"]), "name": str(folder.get("name", folder["id"]))}
        return None

    def set_default_folder(self, user_id: int, folder_id: str, folder_name: str) -> None:
        key = str(user_id)
        self._data["users"].setdefault(key, {})
        self._data["users"][key]["default_folder"] = {
            "id": str(folder_id),
            "name": folder_name,
        }
        self._save()

    def clear_default_folder(self, user_id: int) -> None:
        key = str(user_id)
        if key in self._data["users"]:
            self._data["users"][key].pop("default_folder", None)
            self._save()
