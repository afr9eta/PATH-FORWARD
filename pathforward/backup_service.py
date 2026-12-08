from __future__ import annotations

"""Recherche, fusion et gestion non destructive des anciens backups."""

import os
import json
import re
import shutil
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .utils import EXCEL_EXTENSIONS, PPT_EXTENSIONS, file_metadata, open_file, safe_filename, safe_join, slug


BACKUP_EXTENSIONS = EXCEL_EXTENSIONS | PPT_EXTENSIONS
BACKUP_DIR_NAMES = {"backup", "backups", "back_up", "back_ups"}
VERSION_SUFFIX = re.compile(r"__(?:restored_)?\d{8}_\d{6}(?:_\d+)?$", re.IGNORECASE)


class BackupService:
    def __init__(self, settings, excel_service=None):
        self.settings = settings
        self.excel = excel_service
        self._scan_cache_ttl = float(getattr(settings, "backup_scan_cache_ttl", 3.0))
        self._dirs_cache: dict[tuple[str, str, str], tuple[float, list[Path]]] = {}
        # Une seule exploration Teams/OneDrive peut alimenter tous les
        # sous-scopes d'un projet. Sans cet index, l'écran Backup reparcourait
        # la même arborescence une fois par sous-scope.
        self._source_tree_cache: tuple[float, list[tuple[Path, list[Path]]]] = (0.0, [])
        self._links_lock = threading.RLock()
        self._file_lock = threading.RLock()

    @staticmethod
    def _scope_name(source: bool = False, scope: str | None = None) -> str:
        value = (scope or ("source" if source else "platform")).casefold()
        if value not in {"source", "platform", "trash"}:
            raise ValueError("Portée backup invalide.")
        return value

    def _invalidate(self, project: str | None = None, sub: str | None = None) -> None:
        if not project or not sub:
            self._dirs_cache.clear()
            return
        key_prefix = (slug(project), slug(sub))
        for key in list(self._dirs_cache):
            if key[:2] == key_prefix:
                self._dirs_cache.pop(key, None)

    @staticmethod
    def _base_name(filename: str) -> str:
        path = Path(filename)
        stem = VERSION_SUFFIX.sub("", path.stem)
        return f"{stem}{path.suffix}"

    @classmethod
    def _decorate_item(cls, path: Path, scope: str) -> dict[str, Any]:
        item = file_metadata(path)
        try:
            item["modifiedEpoch"] = path.stat().st_mtime
        except OSError:
            item["modifiedEpoch"] = 0
        item.update({
            "scope": scope,
            "baseName": cls._base_name(path.name),
        })
        return item

    @staticmethod
    def _matching_child(parent: Path, wanted: str) -> Path | None:
        if not parent.exists() or not parent.is_dir():
            return None
        wanted_slug = slug(wanted)
        try:
            children = [child for child in parent.iterdir() if child.is_dir()]
        except OSError:
            return None
        for child in children:
            child_slug = slug(child.name)
            if child_slug == wanted_slug:
                return child
        for child in children:
            child_slug = slug(child.name)
            if wanted_slug and (wanted_slug in child_slug or child_slug in wanted_slug):
                return child
        return None

    def _known_backup_bases(self, source: bool) -> list[Path]:
        if source:
            platform_key = str(self.settings.platform_dir.resolve()).casefold()
            roots = self.settings.root_general_dirs + [
                root for root in self.settings.data_roots
                if str(root.resolve()).casefold() != platform_key
            ]
        else:
            roots = self.settings.data_roots
        bases: list[Path] = []
        for root in roots:
            if root.name.casefold() in BACKUP_DIR_NAMES:
                bases.append(root)
            for name in ("backup", "back up", "backups", "back_ups"):
                bases.append(root / name)
        if not source:
            bases.append(self.settings.platform_dir / "backup")
        result: list[Path] = []
        seen: set[str] = set()
        for base in bases:
            try:
                if base.exists() and base.is_dir() and str(base.resolve()).casefold() not in seen:
                    seen.add(str(base.resolve()).casefold())
                    result.append(base)
            except OSError:
                continue
        return result

    def _source_scan_roots(self) -> list[Path]:
        """Retourne les racines Teams/anciens backups à parcourir une fois.

        Les fichiers peuvent être rangés soit dans ``General/Projet/Sous-scope``,
        soit dans un ancien dossier ``backup``. On couvre les deux formes sans
        connaître le profil Windows de l'utilisateur.
        """
        roots = [
            *self._known_backup_bases(source=True),
            *getattr(self.settings, "root_general_dirs", []),
            *getattr(self.settings, "team_general_roots", []),
        ]
        result: list[Path] = []
        seen: set[str] = set()
        for root in roots:
            try:
                if not root.exists() or not root.is_dir():
                    continue
                key = str(root.resolve()).casefold()
                if key not in seen:
                    seen.add(key)
                    result.append(root)
            except OSError:
                continue
        return result

    def _source_tree(self, force: bool = False) -> list[tuple[Path, list[Path]]]:
        """Indexe les dossiers source avec un TTL court et réutilisable."""
        cached_at, cached = self._source_tree_cache
        now = time.monotonic()
        if not force and cached_at and now - cached_at < self._scan_cache_ttl:
            return [(root, list(directories)) for root, directories in cached]

        indexed: list[tuple[Path, list[Path]]] = []
        for root in self._source_scan_roots():
            directories: list[Path] = []
            try:
                root_depth = len(root.parts)
                for current, dirs, _files in os.walk(root):
                    dirs[:] = [
                        directory for directory in dirs
                        if directory not in {"_deleted_backup", ".git", "__pycache__", "node_modules"}
                        and not directory.startswith("~$")
                    ]
                    current_path = Path(current)
                    directories.append(current_path)
                    if len(current_path.parts) - root_depth >= 8:
                        dirs[:] = []
            except (OSError, ValueError):
                continue
            indexed.append((root, directories))
        self._source_tree_cache = (time.monotonic(), indexed)
        return [(root, list(directories)) for root, directories in indexed]

    def _refresh_source_scan(self) -> None:
        """Force une passe Teams/OneDrive, puis réutilisable pour le projet."""
        self._source_tree(force=True)
        for key in list(self._dirs_cache):
            if key[2] == "source":
                self._dirs_cache.pop(key, None)

    def _find_dirs(self, project: str, sub: str, source: bool, force: bool = False) -> list[Path]:
        project_slug, sub_slug = slug(project), slug(sub)
        scope = "source" if source else "platform"
        cache_key = (project_slug, sub_slug, scope)
        now = time.monotonic()
        cached_at, cached = self._dirs_cache.get(cache_key, (0.0, []))
        if not force and cached_at and now - cached_at < self._scan_cache_ttl:
            return list(cached)
        candidates: list[Path] = []
        if source:
            for path in self.settings.extra_source_backup_dirs.get((project_slug, sub_slug), []):
                if path.exists() and path.is_dir():
                    candidates.append(path)
        for base in self._known_backup_bases(source):
            candidates.extend([
                base / project / sub,
                base / project / safe_filename(sub),
                base / sub,
            ])
        # Tolérance aux anciens noms et aux dossiers déplacés. Pour une
        # actualisation d'un projet, l'index source est partagé par toutes les
        # feuilles Excel : on ne reparcourt pas Teams une fois par sous-scope.
        if source:
            for base, directories in self._source_tree(force=force):
                for current_path in directories:
                    if slug(current_path.name) == sub_slug:
                        parent_slug = slug(current_path.parent.name)
                        if parent_slug == project_slug or project_slug in parent_slug or current_path.parent == base:
                            candidates.append(current_path)
                    current_slug = slug(current_path.name)
                    is_backup_folder = current_slug in BACKUP_DIR_NAMES or "backup" in current_slug
                    if not is_backup_folder and current_path != base:
                        continue
                    full_slug = slug(str(current_path))
                    if sub_slug and sub_slug not in full_slug:
                        continue
                    if project_slug and project_slug not in full_slug and current_path != base:
                        continue
                    candidates.append(current_path)
        result: list[Path] = []
        seen: set[str] = set()
        for directory in candidates:
            try:
                if directory.exists() and directory.is_dir():
                    key = str(directory.resolve()).casefold()
                    if key not in seen:
                        seen.add(key)
                        result.append(directory)
            except OSError:
                continue
        self._dirs_cache[cache_key] = (now, result)
        return result

    def _trash_dirs(self, project: str, sub: str, force: bool = False) -> list[Path]:
        project_slug, sub_slug = slug(project), slug(sub)
        cache_key = (project_slug, sub_slug, "trash")
        now = time.monotonic()
        cached_at, cached = self._dirs_cache.get(cache_key, (0.0, []))
        if not force and cached_at and now - cached_at < self._scan_cache_ttl:
            return list(cached)
        roots = [self.settings.deleted_dir]
        roots.extend(root / "_deleted_backup" for root in self.settings.data_roots)
        source_roots = [
            *getattr(self.settings, "root_general_dirs", []),
            *getattr(self.settings, "team_general_roots", []),
        ]
        candidates: list[Path] = []
        for root in roots:
            candidates.extend([
                root / "backup" / project / sub,
                root / "backup" / project / safe_filename(sub),
                root / project / sub,
            ])
        result: list[Path] = []
        seen: set[str] = set()
        for directory in candidates:
            try:
                if directory.exists() and directory.is_dir():
                    if any(self._is_within(directory, source_root) for source_root in source_roots):
                        continue
                    key = str(directory.resolve()).casefold()
                    if key not in seen:
                        seen.add(key)
                        result.append(directory)
            except OSError:
                continue
        self._dirs_cache[cache_key] = (now, result)
        return result

    def source_dirs(self, project: str, sub: str, force: bool = False) -> list[Path]:
        return self._find_dirs(project, sub, source=True, force=force)

    def platform_dirs(self, project: str, sub: str, force: bool = False) -> list[Path]:
        return self._find_dirs(project, sub, source=False, force=force)

    @staticmethod
    def _files(directory: Path) -> list[Path]:
        try:
            return [
                path for path in directory.iterdir()
                if path.is_file() and not path.name.startswith("~$") and path.suffix.casefold() in BACKUP_EXTENSIONS
            ]
        except OSError:
            return []

    def _list_unique(self, directories: list[Path], scope: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        seen: set[tuple[str, int, int]] = set()
        for directory in directories:
            for path in self._files(directory):
                try:
                    stat = path.stat()
                except OSError:
                    continue
                # Fusion par nom/taille/mtime : deux copies identiques dans plusieurs anciens dossiers
                # ne doivent apparaître qu'une fois dans l'interface.
                key = (path.name.casefold(), stat.st_size, stat.st_mtime_ns)
                if key in seen:
                    continue
                seen.add(key)
                result.append(self._decorate_item(path, scope))
        result.sort(key=lambda item: (item.get("modifiedEpoch", 0), item["name"].casefold()), reverse=True)
        return result

    @staticmethod
    def _group_versions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            key = str(item.get("baseName") or item.get("name") or "").casefold()
            grouped.setdefault(key, []).append(dict(item))
        result: list[dict[str, Any]] = []
        for versions in grouped.values():
            versions.sort(key=lambda item: (item.get("modifiedEpoch", 0), item.get("name", "").casefold()), reverse=True)
            for index, item in enumerate(versions, 1):
                item["version"] = index
                item["latest"] = index == 1
            latest = versions[0]
            result.append({
                "name": latest.get("baseName") or latest.get("name", ""),
                "versionCount": len(versions),
                "latest": latest,
                "versions": versions,
            })
        result.sort(key=lambda item: (
            item.get("latest", {}).get("modifiedEpoch", 0),
            str(item.get("name", "")).casefold(),
        ), reverse=True)
        return result

    def list_backups(
        self,
        project: str,
        sub: str,
        force: bool = False,
        include_completeness: bool = True,
    ) -> dict[str, Any]:
        source = self._list_unique(self.source_dirs(project, sub, force=force), "source")
        platform = self._list_unique(self.platform_dirs(project, sub, force=force), "platform")
        source_keys = {(item["name"].casefold(), item["size"], item["modified"]) for item in source}
        platform = [
            item for item in platform
            if (item["name"].casefold(), item["size"], item["modified"]) not in source_keys
        ]
        trash = self._list_unique(self._trash_dirs(project, sub, force=force), "trash")
        for item in source:
            item["location"] = f"Teams / OneDrive / {project} / {sub}"
        for item in platform:
            item["location"] = f"Plateforme / backup / {project} / {sub}"
        for item in trash:
            item["location"] = f"Corbeille / backup / {project} / {sub}"
        result: dict[str, Any] = {
            "source": source,
            "platform": platform,
            "trash": trash,
            "sourceGroups": self._group_versions(source),
            "platformGroups": self._group_versions(platform),
            "trashGroups": self._group_versions(trash),
        }
        if include_completeness:
            result["completeness"] = self.completeness(project, sub, backup_items=[*source, *platform])
        return result

    def resolve(
        self,
        project: str,
        sub: str,
        filename: str,
        source: bool = False,
        scope: str | None = None,
    ) -> Path | None:
        wanted = Path(filename).name
        resolved_scope = self._scope_name(source=source, scope=scope)
        if resolved_scope == "source":
            directories = self.source_dirs(project, sub)
        elif resolved_scope == "trash":
            directories = self._trash_dirs(project, sub)
        else:
            directories = self.platform_dirs(project, sub)
        for directory in directories:
            path = safe_join(directory, wanted)
            if path and path.exists() and path.is_file():
                return path
        return None

    def open(self, project: str, sub: str, filename: str, source: bool = False, scope: str | None = None) -> Path:
        path = self.resolve(project, sub, filename, source=source, scope=scope)
        if not path:
            raise FileNotFoundError("Backup introuvable.")
        open_file(path)
        return path

    def create_folder(self, project: str, sub: str) -> Path:
        directory = self.settings.platform_dir / "backup" / project / sub
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    @staticmethod
    def _next_available(directory: Path, filename: str) -> Path:
        destination = directory / filename
        if not destination.exists():
            return destination
        path = Path(filename)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        candidate = directory / f"{path.stem}__{stamp}{path.suffix}"
        counter = 2
        while candidate.exists():
            candidate = directory / f"{path.stem}__{stamp}_{counter}{path.suffix}"
            counter += 1
        return candidate

    def _new_path(self, project: str, sub: str, extension: str) -> Path:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        directory = self.create_folder(project, sub)
        filename = f"Backup_{safe_filename(project)}_{safe_filename(sub)}_{stamp}{extension}"
        return self._next_available(directory, filename)

    def create(self, project: str, sub: str, kind: str) -> Path:
        kind = kind.casefold().strip()
        if kind in {"excel", "xlsx"}:
            try:
                import openpyxl
            except ImportError as exc:
                raise RuntimeError("openpyxl est requis pour créer un backup Excel.") from exc
            destination = self._new_path(project, sub, ".xlsx")
            workbook = openpyxl.Workbook()
            worksheet = workbook.active
            worksheet.title = "Backup"
            worksheet["A1"] = "Path Forward Backup"
            worksheet["A2"], worksheet["B2"] = "Projet", project
            worksheet["A3"], worksheet["B3"] = "Sous-scope", sub
            worksheet["A4"], worksheet["B4"] = "Créé le", datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            worksheet["A6"] = "Notes / éléments backup"
            workbook.save(destination)
            self._invalidate(project, sub)
            return destination
        if kind in {"ppt", "pptx", "powerpoint"}:
            try:
                from pptx import Presentation
            except ImportError as exc:
                raise RuntimeError("python-pptx est requis pour créer un backup PowerPoint.") from exc
            destination = self._new_path(project, sub, ".pptx")
            presentation = Presentation()
            slide = presentation.slides.add_slide(presentation.slide_layouts[0])
            slide.shapes.title.text = "Path Forward Backup"
            if len(slide.placeholders) > 1:
                slide.placeholders[1].text = f"Projet : {project}\nSous-scope : {sub}\nCréé le : {datetime.now():%Y-%m-%d %H:%M:%S}"
            presentation.save(destination)
            self._invalidate(project, sub)
            return destination
        raise ValueError("Type invalide : choisir Excel ou PowerPoint.")

    def upload(self, project: str, sub: str, filename: str, content: bytes) -> Path:
        safe_name = Path(filename).name
        if Path(safe_name).suffix.casefold() not in BACKUP_EXTENSIONS:
            raise ValueError("Seuls les fichiers Excel (.xlsx, .xls, .xlsm) ou PowerPoint (.pptx, .ppt) sont acceptés.")
        directory = self.create_folder(project, sub)
        destination = safe_join(directory, safe_name)
        if not destination:
            raise ValueError("Nom de fichier refusé.")
        if destination.exists():
            destination = self._next_available(directory, safe_name)
        destination.write_bytes(content)
        self._invalidate(project, sub)
        return destination

    @staticmethod
    def _is_within(path: Path, root: Path) -> bool:
        try:
            path.resolve().relative_to(root.resolve())
            return True
        except (OSError, ValueError):
            return False

    def _scope_catalog(self, project: str = "", sub: str = "", force: bool = False) -> list[tuple[str, str]]:
        """Charge le catalogue Excel utilisé pour ranger les anciens fichiers."""
        if self.excel is None:
            return []
        try:
            data = self.excel.load(force=force)
        except Exception:
            return []
        wanted_project = slug(project)
        wanted_sub = slug(sub)
        result: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for item in data.get("projects", []):
            project_name = str(item.get("label", "")).strip()
            if wanted_project and slug(project_name) != wanted_project:
                continue
            for scope in item.get("subs", []):
                sub_name = str(scope.get("name", "")).strip()
                if not sub_name or (wanted_sub and slug(sub_name) != wanted_sub):
                    continue
                key = (slug(project_name), slug(sub_name))
                if key not in seen:
                    seen.add(key)
                    result.append((project_name, sub_name))
        return result

    def _platform_backup_roots(self) -> list[Path]:
        """Racines modifiables de la plateforme, jamais les racines Teams."""
        roots = [*self._known_backup_bases(source=False), self.settings.platform_dir / "backup"]
        source_roots = [
            *getattr(self.settings, "root_general_dirs", []),
            *getattr(self.settings, "team_general_roots", []),
        ]
        result: list[Path] = []
        seen: set[str] = set()
        for root in roots:
            try:
                if not root.exists() or not root.is_dir():
                    continue
                if any(self._is_within(root, source_root) for source_root in source_roots):
                    continue
                key = str(root.resolve()).casefold()
                if key not in seen:
                    seen.add(key)
                    result.append(root)
            except OSError:
                continue
        return result

    @staticmethod
    def _scope_match(path: Path, scopes: list[tuple[str, str]]) -> tuple[str, str] | None:
        """Identifie un sous-scope uniquement quand le signal est non ambigu."""
        path_parts = [slug(part) for part in path.parent.parts]
        filename_slug = slug(path.stem)
        scored: list[tuple[int, tuple[str, str]]] = []
        for project, sub in scopes:
            project_slug, sub_slug = slug(project), slug(sub)
            if not sub_slug:
                continue
            sub_in_path = sub_slug in path_parts
            sub_in_name = sub_slug in filename_slug
            if not sub_in_path and not sub_in_name:
                continue
            score = 0
            if sub_in_path:
                score += 100
            if sub_in_name:
                score += 45
            if project_slug in path_parts:
                score += 80
            if project_slug and project_slug in filename_slug:
                score += 20
            if any(first == project_slug and second == sub_slug for first, second in zip(path_parts, path_parts[1:])):
                score += 100
            scored.append((score, (project, sub)))
        if not scored:
            return None
        scored.sort(key=lambda item: item[0], reverse=True)
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            return None
        return scored[0][1]

    def organize_platform(self, project: str = "", sub: str = "") -> dict[str, Any]:
        """Range les anciens backups plateforme dans Projet/Sous-scope.

        Seuls les dossiers de la plateforme sont modifiés. Les fichiers
        Teams/OneDrive sont exclus et restent à leur emplacement d'origine.
        Un fichier impossible à rattacher est conservé et signalé à l'interface.
        """
        with self._file_lock:
            scopes = self._scope_catalog(project, sub, force=True)
            if not scopes:
                return {
                    "scanned": 0,
                    "moved": [],
                    "unresolved": [],
                    "errors": [],
                    "message": "Aucun sous-projet Excel correspondant n'a été trouvé.",
                }

            canonical_root = self.settings.platform_dir / "backup"
            canonical_pairs = {(slug(item[0]), slug(item[1])) for item in scopes}
            moved: list[dict[str, Any]] = []
            unresolved: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = []
            scanned = 0
            already = 0
            seen_files: set[str] = set()

            for root in self._platform_backup_roots():
                try:
                    for current, dirs, filenames in os.walk(root):
                        dirs[:] = [
                            directory for directory in dirs
                            if directory not in {"_deleted_backup", ".git", "__pycache__", "node_modules"}
                            and not directory.startswith("~$")
                        ]
                        for filename in filenames:
                            path = Path(current) / filename
                            if path.name.startswith("~$") or path.suffix.casefold() not in BACKUP_EXTENSIONS:
                                continue
                            try:
                                resolved_key = str(path.resolve()).casefold()
                            except OSError:
                                resolved_key = str(path).casefold()
                            if resolved_key in seen_files:
                                continue
                            seen_files.add(resolved_key)
                            scanned += 1

                            try:
                                relative = path.resolve().relative_to(canonical_root.resolve())
                                if len(relative.parts) >= 3 and (
                                    slug(relative.parts[0]), slug(relative.parts[1])
                                ) in canonical_pairs:
                                    already += 1
                                    continue
                            except (OSError, ValueError):
                                pass

                            match = self._scope_match(path, scopes)
                            if not match:
                                unresolved.append({
                                    "name": path.name,
                                    "reason": "Sous-projet impossible à identifier automatiquement.",
                                })
                                continue
                            target_project, target_sub = match
                            destination_dir = self.create_folder(target_project, target_sub)
                            destination = self._next_available(destination_dir, path.name)
                            if destination.resolve() == path.resolve():
                                already += 1
                                continue
                            try:
                                shutil.move(str(path), str(destination))
                                moved.append({
                                    "name": path.name,
                                    "project": target_project,
                                    "sub": target_sub,
                                    "destination": f"{target_project} / {target_sub} / {destination.name}",
                                })
                            except OSError as exc:
                                errors.append({"name": path.name, "error": str(exc)})
                except OSError as exc:
                    errors.append({"name": root.name, "error": str(exc)})

            self._dirs_cache.clear()
            message = f"{len(moved)} backup(s) rangé(s) dans la plateforme."
            if unresolved:
                message += f" {len(unresolved)} fichier(s) conservé(s) car le sous-projet est incertain."
            return {
                "scanned": scanned,
                "already": already,
                "moved": moved,
                "unresolved": unresolved,
                "errors": errors,
                "message": message,
            }

    def delete(self, project: str, sub: str, filename: str) -> Path:
        source = self.resolve(project, sub, filename, source=False)
        if not source:
            raise FileNotFoundError("Backup plateforme introuvable.")
        trash = self.settings.deleted_dir / "backup" / project / sub
        trash.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        destination = self._next_available(trash, f"{source.stem}__{stamp}{source.suffix}")
        shutil.move(str(source), str(destination))
        self._invalidate(project, sub)
        return destination

    def restore(self, project: str, sub: str, filename: str) -> Path:
        """Restaure un backup de la corbeille sans écraser une version actuelle."""
        source = self.resolve(project, sub, filename, scope="trash")
        if not source:
            raise FileNotFoundError("Backup de la corbeille introuvable.")
        directory = self.create_folder(project, sub)
        destination = self._next_available(directory, self._base_name(source.name))
        shutil.move(str(source), str(destination))
        self._invalidate(project, sub)
        return destination

    def empty_trash(self, project: str, sub: str) -> dict[str, Any]:
        """Supprime définitivement les essais de la corbeille du sous-scope.

        Cette action est séparée de ``delete`` et ne touche pas aux dossiers
        ``_deleted_backup`` qui se trouvent dans Teams/OneDrive. Elle est
        déclenchée uniquement par le bouton confirmé dans l'interface.
        """
        if not project or not sub:
            raise ValueError("Projet ou sous-scope manquant.")
        source_roots = [
            *getattr(self.settings, "root_general_dirs", []),
            *getattr(self.settings, "team_general_roots", []),
        ]
        removed: list[str] = []
        errors: list[dict[str, str]] = []
        with self._file_lock:
            for directory in self._trash_dirs(project, sub, force=True):
                if any(self._is_within(directory, source_root) for source_root in source_roots):
                    continue
                for path in self._files(directory):
                    try:
                        path.unlink()
                        removed.append(path.name)
                    except OSError as exc:
                        errors.append({"name": path.name, "error": str(exc)})
            self._invalidate(project, sub)
        return {
            "project": project,
            "sub": sub,
            "deleted": len(removed),
            "files": removed,
            "errors": errors,
            "message": f"{len(removed)} backup(s) supprimé(s) définitivement de la corbeille.",
        }

    @property
    def _links_path(self) -> Path:
        return self.settings.platform_dir / "backup_links.json"

    def _read_links(self) -> list[dict[str, Any]]:
        with self._links_lock:
            try:
                value = json.loads(self._links_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return []
            return value if isinstance(value, list) else []

    def _write_links(self, links: list[dict[str, Any]]) -> None:
        with self._links_lock:
            self._links_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._links_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(links, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(self._links_path)

    def list_links(
        self,
        project: str,
        sub: str,
        kpi: str | None = None,
        period: str | None = None,
    ) -> list[dict[str, Any]]:
        project_slug, sub_slug = slug(project), slug(sub)
        result: list[dict[str, Any]] = []
        for item in self._read_links():
            if slug(item.get("project")) != project_slug or slug(item.get("sub")) != sub_slug:
                continue
            if kpi is not None and str(item.get("kpi", "")) != str(kpi):
                continue
            if period is not None and str(item.get("period", "")) != str(period):
                continue
            scope = self._scope_name(scope=item.get("scope", "platform"))
            path = self.resolve(project, sub, str(item.get("name", "")), scope=scope)
            public = dict(item)
            public["scope"] = scope
            public["exists"] = bool(path)
            result.append(public)
        result.sort(key=lambda item: str(item.get("created", "")), reverse=True)
        return result

    def link_backup(
        self,
        project: str,
        sub: str,
        kpi: str,
        period: str,
        filename: str,
        scope: str = "platform",
        row_index: int | None = None,
    ) -> dict[str, Any]:
        scope = self._scope_name(scope=scope)
        if scope == "trash":
            raise ValueError("Un backup supprimé ne peut pas être lié à un KPI.")
        if not kpi or not filename:
            raise ValueError("KPI ou backup manquant.")
        if not self.resolve(project, sub, filename, scope=scope):
            raise FileNotFoundError("Backup introuvable pour ce lien KPI.")
        links = self._read_links()
        for item in links:
            if (
                slug(item.get("project")) == slug(project)
                and slug(item.get("sub")) == slug(sub)
                and str(item.get("kpi", "")) == str(kpi)
                and str(item.get("period", "")) == str(period)
                and str(item.get("name", "")) == Path(filename).name
                and str(item.get("scope", "platform")) == scope
            ):
                return item
        item = {
            "id": uuid.uuid4().hex,
            "project": project,
            "sub": sub,
            "kpi": str(kpi),
            "period": str(period),
            "name": Path(filename).name,
            "scope": scope,
            "rowIndex": row_index,
            "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        links.append(item)
        self._write_links(links)
        return item

    def unlink_backup(self, link_id: str) -> bool:
        if not link_id:
            return False
        links = self._read_links()
        filtered = [item for item in links if str(item.get("id", "")) != str(link_id)]
        if len(filtered) == len(links):
            return False
        self._write_links(filtered)
        return True

    def get_link(self, link_id: str) -> dict[str, Any] | None:
        """Retourne le lien brut afin que le serveur controle son perimetre."""
        if not link_id:
            return None
        return next(
            (dict(item) for item in self._read_links() if str(item.get("id", "")) == str(link_id)),
            None,
        )

    @staticmethod
    def _parse_datetime(value: Any) -> datetime | None:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            pass
        for pattern in (
            "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d/%m/%Y %H:%M:%S",
            "%d/%m/%Y", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y",
        ):
            try:
                return datetime.strptime(text, pattern)
            except ValueError:
                continue
        return None

    def _latest_kpi_update(self, project: str, sub: str) -> datetime | None:
        if self.excel is None:
            return None
        try:
            data = self.excel.load()
        except Exception:
            return None
        project_item = next(
            (item for item in data.get("projects", []) if slug(item.get("label")) == slug(project)),
            None,
        )
        if not project_item:
            return None
        scope = next(
            (item for item in project_item.get("subs", []) if slug(item.get("name")) == slug(sub)),
            None,
        )
        if not scope:
            return self._parse_datetime(data.get("updated"))
        headers = scope.get("headers", [])
        date_indexes = [
            index for index, header in enumerate(headers)
            if "date" in slug(header) or slug(header) in {"updated", "update", "last_update"}
        ]
        values: list[datetime] = []
        for row in scope.get("rows", []):
            for index in date_indexes:
                if index < len(row):
                    parsed = self._parse_datetime(row[index])
                    if parsed:
                        values.append(parsed)
        return max(values) if values else self._parse_datetime(data.get("updated"))

    def completeness(
        self,
        project: str,
        sub: str,
        backup_items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if backup_items is None:
            data = self.list_backups(project, sub, include_completeness=False)
            backup_items = [*data.get("source", []), *data.get("platform", [])]
        latest = max(backup_items, key=lambda item: item.get("modifiedEpoch", 0), default=None)
        kpi_date = self._latest_kpi_update(project, sub)
        kpi_epoch = kpi_date.timestamp() if kpi_date else None
        backup_epoch = latest.get("modifiedEpoch") if latest else None
        if not latest:
            status = "missing"
            status_label = "Aucun backup"
        elif kpi_epoch is None:
            status = "unknown"
            status_label = "KPI sans date"
        elif backup_epoch is not None and backup_epoch < kpi_epoch:
            status = "stale"
            status_label = "Backup plus ancien que le KPI"
        else:
            status = "ok"
            status_label = "À jour"
        return {
            "project": project,
            "sub": sub,
            "backupCount": len(backup_items),
            "lastBackup": latest.get("modified") if latest else "",
            "lastBackupFile": latest.get("name") if latest else "",
            "lastKpiUpdate": kpi_date.strftime("%Y-%m-%d %H:%M:%S") if kpi_date else "",
            "status": status,
            "statusLabel": status_label,
            "stale": status == "stale",
        }

    def completeness_for_project(self, project: str, force: bool = False) -> list[dict[str, Any]]:
        if self.excel is None:
            return []
        try:
            data = self.excel.load(force=force)
        except Exception:
            return []
        project_item = next(
            (item for item in data.get("projects", []) if slug(item.get("label")) == slug(project)),
            None,
        )
        if not project_item:
            return []
        result: list[dict[str, Any]] = []
        for scope in project_item.get("subs", []):
            sub = str(scope.get("name", ""))
            listing = self.list_backups(project, sub, force=force, include_completeness=False)
            items = [*listing.get("source", []), *listing.get("platform", [])]
            result.append(self.completeness(project, sub, backup_items=items))
        return result

    def overview_for_project(self, project: str, force: bool = False) -> list[dict[str, Any]]:
        """Retourne les backups organisés par sous-scope Excel.

        ``force=True`` est utilisé par le bouton d'actualisation : le fichier
        Excel et les racines Teams/OneDrive sont relus immédiatement, puis la
        même exploration source est partagée par toutes les feuilles du projet.
        """
        if self.excel is None:
            return []
        try:
            data = self.excel.load(force=force)
        except Exception:
            return []
        project_item = next(
            (item for item in data.get("projects", []) if slug(item.get("label")) == slug(project)),
            None,
        )
        if not project_item:
            return []

        if force:
            self._dirs_cache.clear()
            self._refresh_source_scan()

        result: list[dict[str, Any]] = []
        for scope in project_item.get("subs", []):
            sub = str(scope.get("name", ""))
            # Le scan source forcé a déjà été effectué au niveau projet.
            listing = self.list_backups(project, sub, force=False, include_completeness=False)
            files = [*listing.get("source", []), *listing.get("platform", [])]
            result.append({
                "project": project_item.get("label", project),
                "sub": sub,
                "source": listing.get("source", []),
                "platform": listing.get("platform", []),
                "trash": listing.get("trash", []),
                "sourceGroups": listing.get("sourceGroups", []),
                "platformGroups": listing.get("platformGroups", []),
                "trashGroups": listing.get("trashGroups", []),
                "completeness": self.completeness(project, sub, backup_items=files),
            })
        return result
