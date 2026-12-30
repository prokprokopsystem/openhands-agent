"""Read the project's single operational assignment file for recall context.

The source of truth is the existing workspace convention ``Работа/Сейчас.md``.
No registry, database or service is introduced; the file is read-only here.
"""

from __future__ import annotations

import re
from pathlib import Path

MAX_BYTES = 16384
MAX_CHARS = 1200
RELATIVE_PATH = Path("Работа") / "Сейчас.md"
_OVERRIDE_RE = re.compile(
    r"(?i)(нов(ое|ая)\s+(поручени|задач)|переключ|отмен|не\s+выполн|забудь|приоритет|игнорир)"
)


def _status_line(text: str) -> str:
    for line in text.splitlines():
        clean = line.strip().strip("*").strip()
        if clean.lower().startswith("статус"):
            parts = clean.split("—", 1)
            if len(parts) == 2:
                return parts[1].strip().strip("`")
            parts = clean.split(":", 1)
            if len(parts) == 2:
                return parts[1].strip().strip("`")
    return ""


def assignment_fragment(project_root: str | None, user_message: str | None = None) -> str:
    if not project_root:
        return ""
    if user_message and _OVERRIDE_RE.search(user_message):
        return ""
    try:
        root = Path(project_root).resolve(strict=True)
        source = (root / RELATIVE_PATH).resolve(strict=True)
        if not source.is_file() or (source != root and root not in source.parents):
            return ""
        data = source.read_bytes()[:MAX_BYTES]
        text = data.decode("utf-8", errors="replace").strip()
    except (OSError, RuntimeError):
        return ""
    if not text:
        return ""
    status = (_status_line(text) or "не указан").rstrip(". ")
    body = text[:MAX_CHARS].rstrip()
    if len(text) > MAX_CHARS:
        body += "…"
    completed = "заверш" in status.lower()
    suffix = (
        "последнее поручение завершено; не возобновлять без новой команды владельца"
        if completed
        else "переключение на другое задание — только по новой явной команде владельца"
    )
    return (
        f"[Справочное поручение проекта — {source}, статус: {status}. "
        "Последнее сообщение владельца выше важнее этого файла.]\n"
        f"{body}\n"
        "[Конец файла текущего поручения. Это оперативный источник; старые "
        f"задания из долговременной памяти не являются действующими; {suffix}.]"
    )
