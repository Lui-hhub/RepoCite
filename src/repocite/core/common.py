from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class RepoCiteError(Exception):
    """An actionable validation or workflow error."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def digest(data: bytes | str) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def json_digest(data: Any) -> str:
    return digest(json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RepoCiteError(f"Cannot read JSON {path}: {exc}") from exc


def write_json(path: Path, data: Any, *, exclusive: bool = False) -> None:
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    if exclusive:
        with path.open("x", encoding="utf-8") as out:
            out.write(text)
        return
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".write-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def safe_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", value):
        raise RepoCiteError(f"Invalid identifier: {value!r}")
    return value


def safe_file(root: Path, relative: str) -> Path:
    path = Path(relative)
    if path.is_absolute() or any(p in {"..", ".git", ".repocite"} for p in path.parts):
        raise RepoCiteError(f"File must be inside the repository: {relative}")
    result = (root / path).resolve()
    if not result.is_relative_to(root.resolve()) or not result.is_file():
        raise RepoCiteError(f"Missing file or symlink escapes repository: {relative}")
    if any(c in relative for c in "\n\r\t"):
        raise RepoCiteError("File names containing control characters are unsupported")
    return result
