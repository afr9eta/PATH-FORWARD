from __future__ import annotations

"""Gestion des PPT PathForward propres à chaque sous-scope."""

import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from .utils import PPT_EXTENSIONS, file_metadata, open_file, safe_filename, safe_join, slug


class PptService:
    def __init__(self, settings):
        self.settings = settings

    def platform_folder(self, project: str, sub: str, create: bool = False) -> Path:
        directory = self.settings.platform_dir / "pathforward_ppt" / project / sub
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        return directory

    def source_path(self, project: str, sub: str) -> Path | None:
        key = (slug(project), slug(sub))
        configured = self.settings.pathforward_ppts.get(key)
        if configured and configured.exists():
            return configured
        for (project_key, sub_key), path in self.settings.pathforward_ppts.items():
            if project_key == key[0] and (sub_key in key[1] or key[1] in sub_key) and path.exists():
                return path
        # Recherche limitée dans les racines déjà identifiées.
        for root in self.settings.data_roots:
            candidates = [
                root / "pathforward_ppt" / project / sub,
                root / "PathForward PPT" / project / sub,
                root / project / sub,
            ]
            for directory in candidates:
                if not directory.exists() or not directory.is_dir():
                    continue
                try:
                    files = [path for path in directory.iterdir() if path.is_file() and path.suffix.casefold() in PPT_EXTENSIONS]
                except OSError:
                    files = []
                if files:
                    return max(files, key=lambda path: path.stat().st_mtime_ns)
        return None

    def list_platform(self, project: str, sub: str) -> list[dict[str, Any]]:
        directory = self.platform_folder(project, sub)
        result: list[dict[str, Any]] = []
        try:
            for path in directory.iterdir():
                if path.is_file() and path.suffix.casefold() in PPT_EXTENSIONS and not path.name.startswith("~$"):
                    result.append(file_metadata(path))
        except OSError:
            pass
        result.sort(key=lambda item: item["modified"], reverse=True)
        return result

    def platform_path(self, project: str, sub: str) -> Path | None:
        files = self.list_platform(project, sub)
        return self.platform_folder(project, sub) / files[0]["name"] if files else None

    def info(self, project: str, sub: str) -> dict[str, Any]:
        source = self.source_path(project, sub)
        platform = self.platform_path(project, sub)
        selected = platform or source
        return {
            "hasSource": bool(source and source.exists()),
            "hasPlatform": bool(platform and platform.exists()),
            "pptName": selected.name if selected else "",
            "slideNo": self.settings.path_forward_slide_no,
        }

    def ensure_platform(self, project: str, sub: str) -> Path:
        existing = self.platform_path(project, sub)
        if existing:
            return existing
        source = self.source_path(project, sub)
        if not source:
            raise FileNotFoundError("PowerPoint PathForward source introuvable.")
        directory = self.platform_folder(project, sub, create=True)
        destination = directory / safe_filename(source.name)
        shutil.copy2(source, destination)
        return destination

    def open(self, project: str, sub: str) -> Path:
        path = self.ensure_platform(project, sub)
        open_file(path)
        return path

    def upload(self, project: str, sub: str, filename: str, content: bytes) -> Path:
        safe_name = Path(filename).name
        if Path(safe_name).suffix.casefold() not in PPT_EXTENSIONS:
            raise ValueError("Seuls les fichiers PowerPoint .ppt ou .pptx sont acceptés.")
        directory = self.platform_folder(project, sub, create=True)
        self.delete_all(project, sub)
        destination = safe_join(directory, safe_name)
        if not destination:
            raise ValueError("Nom de fichier refusé.")
        destination.write_bytes(content)
        return destination

    def delete_all(self, project: str, sub: str) -> int:
        directory = self.platform_folder(project, sub)
        if not directory.exists():
            return 0
        trash = self.settings.deleted_dir / "pathforward_ppt" / project / sub
        trash.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        count = 0
        try:
            for path in directory.iterdir():
                if path.is_file() and path.suffix.casefold() in PPT_EXTENSIONS:
                    shutil.move(str(path), str(trash / f"{path.stem}__{stamp}{path.suffix}"))
                    count += 1
        except OSError:
            pass
        return count
