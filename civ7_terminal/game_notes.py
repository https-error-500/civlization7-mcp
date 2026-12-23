"""Persistent cross-turn game notes for the playing model.

A long Civ7 game outlives the host agent's context window: plans, denounce
countdowns, war targets and unit assignments get compacted away. This module
is a tiny file-backed note list that survives turns and is echoed back in
every scan_todos response (field ``gameNotes``) so the model does not have to
remember to go looking for it.

Storage: JSON at CIV7_NOTES_PATH (default ./game_notes.json), written
atomically after each mutation. All operations are safe to call when the file
does not exist yet.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

_lock = threading.Lock()


def notes_path() -> Path:
    override = os.environ.get("CIV7_NOTES_PATH")
    return Path(override) if override else Path("game_notes.json")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _empty() -> dict[str, Any]:
    return {"nextId": 1, "notes": []}


def _load() -> dict[str, Any]:
    path = notes_path()
    if not path.exists():
        return _empty()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("notes"), list):
            return _empty()
        if not isinstance(data.get("nextId"), int):
            ids = [n.get("id", 0) for n in data["notes"] if isinstance(n, dict)]
            data["nextId"] = (max(ids) + 1) if ids else 1
        return data
    except (OSError, json.JSONDecodeError, TypeError):
        return _empty()


def _save(data: dict[str, Any]) -> None:
    path = notes_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def list_notes() -> list[dict[str, Any]]:
    with _lock:
        return list(_load().get("notes") or [])


def add_note(text: str, turn: Optional[int] = None) -> dict[str, Any]:
    text = (text or "").strip()
    if not text:
        raise ValueError("text is required for action=add")
    with _lock:
        data = _load()
        note = {
            "id": data["nextId"],
            "text": text,
            "turn": turn,
            "createdAt": _now(),
            "updatedAt": _now(),
        }
        data["nextId"] += 1
        data["notes"].append(note)
        _save(data)
        return note


def update_note(note_id: int, text: str, turn: Optional[int] = None) -> Optional[dict[str, Any]]:
    text = (text or "").strip()
    if not text:
        raise ValueError("text is required for action=update")
    with _lock:
        data = _load()
        for n in data["notes"]:
            if isinstance(n, dict) and n.get("id") == note_id:
                n["text"] = text
                if turn is not None:
                    n["turn"] = turn
                n["updatedAt"] = _now()
                _save(data)
                return n
        return None


def remove_note(note_id: int) -> bool:
    with _lock:
        data = _load()
        before = len(data["notes"])
        data["notes"] = [n for n in data["notes"] if not (isinstance(n, dict) and n.get("id") == note_id)]
        if len(data["notes"]) == before:
            return False
        _save(data)
        return True


def clear_notes() -> int:
    with _lock:
        data = _load()
        count = len(data["notes"])
        data["notes"] = []
        _save(data)
        return count


def read_notes_for_scan(limit: int = 30, max_chars: int = 400) -> list[dict[str, Any]]:
    """Compact view attached to scan_todos (empty list when no notes exist)."""
    try:
        notes = list_notes()
    except Exception:
        return []
    out = []
    for n in notes[:limit]:
        if not isinstance(n, dict):
            continue
        text = str(n.get("text") or "")
        if len(text) > max_chars:
            text = text[:max_chars] + "..."
        out.append({"id": n.get("id"), "text": text, "turn": n.get("turn")})
    return out
