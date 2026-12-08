from __future__ import annotations

"""Petites fonctions partagées par les services."""

import mimetypes
import os
import re
import subprocess
import sys
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Any


IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
PPT_EXTENSIONS = {".ppt", ".pptx", ".pptm"}
EXCEL_EXTENSIONS = {".xls", ".xlsx", ".xlsm"}


def clean(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.strftime("%b. %Y")
    if isinstance(value, float):
        return f"{value:.6f}".rstrip("0").rstrip(".")
    return str(value).replace("\u200b", "").strip()


def slug(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", "_", text.casefold()).strip("_")


def safe_filename(value: Any) -> str:
    result = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "")).strip("._")
    return result or "file"


def safe_join(root: Path, *parts: str) -> Path | None:
    try:
        base = root.resolve()
        target = base.joinpath(*[str(part) for part in parts]).resolve()
        target.relative_to(base)
        return target
    except (OSError, ValueError):
        return None


def to_number(value: Any) -> float | None:
    text = clean(value).casefold()
    if not text or text in {"-", "n/a", "na"}:
        return None
    multiplier = 1.0
    if re.search(r"k€|k$|\bk\b", text):
        multiplier = 1_000.0
    if re.search(r"m€|\bm\b", text):
        multiplier = 1_000_000.0
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".")
    elif "," in text:
        text = text.replace(",", ".")
    text = re.sub(r"[^0-9.\-]", "", text)
    if text in {"", "-", ".", "-."}:
        return None
    try:
        return float(text) * multiplier
    except ValueError:
        return None


def parse_multipart(body: bytes, boundary: bytes):
    """Parseur minimal pour les imports locaux, sans dépendance CGI dépréciée."""
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    separator = b"--" + boundary
    for part in body.split(separator):
        part = part.strip(b"\r\n")
        if not part or part == b"--":
            continue
        head, marker, content = part.partition(b"\r\n\r\n")
        if not marker:
            continue
        headers = head.decode("utf-8", "replace")
        name_match = re.search(r'name="([^"]*)"', headers)
        if not name_match:
            continue
        name = name_match.group(1)
        filename_match = re.search(r'filename="([^"]*)"', headers)
        content = content.rstrip(b"\r\n")
        if filename_match:
            files[name] = (os.path.basename(filename_match.group(1)), content)
        else:
            fields[name] = content.decode("utf-8", "replace")
    return fields, files


def open_file(path: Path) -> None:
    if sys.platform.startswith("win"):
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def file_metadata(path: Path) -> dict[str, Any]:
    stat = path.stat()
    return {
        "name": path.name,
        "size": stat.st_size,
        "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
    }


def content_type(path: Path) -> str:
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"
