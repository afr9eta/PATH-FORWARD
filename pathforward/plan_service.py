from __future__ import annotations

"""Plan de saisie : images d'abord, PowerPoint uniquement sur action explicite."""

import hashlib
import json
import os
import re
import shutil
import sys
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from .config import (
    NO_PLAN_SUBSCOPE_SLUGS,
    PLAN_FIXED_RANGES,
    PLAN_SECTION_ALIASES,
    discover_team_general_roots,
)
from .utils import IMAGE_EXTENSIONS, PPT_EXTENSIONS, file_metadata, open_file, safe_filename, safe_join, slug


# v14 invalide les anciens aperçus ROE/WCA : ces deux sous-scopes n'ont pas de
# Plan de saisie et ne doivent jamais hériter d'un PPT Teams/cache/master.
PLAN_CACHE_VERSION = "plan_fast_cache_v14"

# Une slide est un « Plan de saisie » lorsqu'elle contient au moins deux de
# ces rubriques. Les groupes de mots rendent la détection tolérante aux retours
# à la ligne, aux deux-points et au symbole & dans le PPT.
PLAN_SLIDE_HEADING_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Objectives", ("objective", "objectives")),
    ("Accomplishments and progress this period", ("accomplishments", "progress", "period")),
    ("Key Risks & Issues", ("key", "risk", "risks", "issue", "issues")),
    ("Goals for Next Period", ("goals", "next", "period")),
)

# Alias métier entre le nom de feuille/sous-scope et le dossier Teams réel.
# Exemple : la feuille peut être « France JD » alors que le canal synchronisé
# s'appelle « France-Jacob Delafon ».
TEAMS_SUBSCOPE_DIR_ALIASES: dict[str, set[str]] = {
    "france_jd": {"france_jacob_delafon"},
    "france_jacob_delafon": {"france_jd"},
}


class PlanService:
    def __init__(self, settings):
        self.settings = settings
        self._slide_count_cache: dict[tuple[str, int, int], int | None] = {}
        self._master_candidates_cache: tuple[float, list[Path]] = (0.0, [])
        self._scope_dirs_cache: dict[tuple[str, str], tuple[float, list[Path]]] = {}
        self._image_scan_cache: dict[tuple[str, str], tuple[float, list[Path]]] = {}
        self._source_ppt_files_cache: tuple[float, list[Path]] = (0.0, [])
        self._source_ppt_cache: dict[tuple[str, str], tuple[float, Path | None]] = {}
        self._teams_scope_dirs_cache: dict[tuple[str, str], tuple[float, list[Path]]] = {}
        self._teams_scope_ppt_files_cache: dict[tuple[str, str], tuple[float, list[Path]]] = {}
        self._heading_slide_cache: dict[tuple[str, int, int], list[dict[str, Any]]] = {}
        self._plan_text_cache: dict[tuple[str, int, int], dict[str, Any]] = {}
        self._team_roots_refresh_at = 0.0
        self._scan_cache_ttl = 2.0
        self.install_bundled_master()

    # ---------- Master global ----------
    @staticmethod
    def required_master_slides() -> int:
        return max(last for _first, last in PLAN_FIXED_RANGES.values())

    def _slide_count(self, path: Path, allow_com: bool = False) -> int | None:
        try:
            stat = path.stat()
            key = (str(path.resolve()).casefold(), stat.st_mtime_ns, stat.st_size)
        except OSError:
            return None
        if key in self._slide_count_cache:
            return self._slide_count_cache[key]

        count: int | None = None
        if path.suffix.casefold() in {".pptx", ".pptm"}:
            try:
                from pptx import Presentation
                count = len(Presentation(str(path)).slides)
            except Exception:
                count = None
        if count is None and allow_com and sys.platform.startswith("win"):
            count = self._com_slide_count(path)
        self._slide_count_cache[key] = count
        return count

    @staticmethod
    def _com_slide_count(path: Path) -> int | None:
        pythoncom = None
        powerpoint = None
        presentation = None
        try:
            import pythoncom  # type: ignore
            import win32com.client  # type: ignore
            pythoncom.CoInitialize()
            try:
                powerpoint = win32com.client.DispatchEx("PowerPoint.Application")
            except Exception:
                powerpoint = win32com.client.Dispatch("PowerPoint.Application")
            presentation = powerpoint.Presentations.Open(str(path), WithWindow=False)
            return int(presentation.Slides.Count)
        except Exception:
            return None
        finally:
            try:
                if presentation is not None:
                    presentation.Close()
            except Exception:
                pass
            try:
                if powerpoint is not None:
                    powerpoint.Quit()
            except Exception:
                pass
            try:
                if pythoncom is not None:
                    pythoncom.CoUninitialize()
            except Exception:
                pass

    def _is_full_master(self, path: Path, allow_com: bool = False) -> bool:
        count = self._slide_count(path, allow_com=allow_com)
        return bool(count and count >= self.required_master_slides())

    @staticmethod
    def _shape_text(shape: Any) -> list[str]:
        """Lit le texte des zones, tableaux et groupes d'une slide PPTX."""
        values: list[str] = []
        try:
            if getattr(shape, "has_text_frame", False):
                values.append(str(shape.text or ""))
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    values.extend(str(cell.text or "") for cell in row.cells)
            nested = getattr(shape, "shapes", None)
            if nested is not None:
                for child in nested:
                    values.extend(PlanService._shape_text(child))
        except Exception:
            # Une forme non lisible ne doit jamais empêcher l'affichage du plan.
            pass
        return values

    @staticmethod
    def _heading_labels(text: str) -> list[str]:
        # slug() rend la détection indépendante de la casse, des accents,
        # des retours à la ligne et des signes « & » / « : » utilisés dans
        # les titres PowerPoint.
        words = set(re.findall(r"[a-z]+", slug(text)))
        labels: list[str] = []
        for label, required in PLAN_SLIDE_HEADING_GROUPS:
            if label == "Objectives":
                matched = bool(words & set(required))
            elif label == "Key Risks & Issues":
                matched = (
                    "key" in words
                    and bool(words & {"risk", "risks"})
                    and bool(words & {"issue", "issues"})
                )
            elif label == "Goals for Next Period":
                matched = bool(words & {"goal", "goals"}) and "next" in words and "period" in words
            else:
                matched = all(word in words for word in required)
            if matched:
                labels.append(label)
        return labels

    @staticmethod
    def _xml_matching_plan_slides(path: Path) -> list[dict[str, Any]]:
        """Secours léger lorsque python-pptx ne parvient pas à lire un PPTX.

        Les présentations Teams peuvent contenir des extensions ou des objets
        que python-pptx ne comprend pas encore. Le texte des zones reste alors
        lisible directement dans les XML de ``ppt/slides`` sans démarrer
        PowerPoint et sans modifier le fichier synchronisé.
        """
        matches: list[dict[str, Any]] = []
        try:
            with zipfile.ZipFile(path) as archive:
                names = [
                    name for name in archive.namelist()
                    if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)
                ]
                names.sort(key=lambda name: int(re.search(r"(\d+)", name).group(1)))
                for name in names:
                    root = ElementTree.fromstring(archive.read(name))
                    text = "\n".join(
                        str(node.text or "")
                        for node in root.iter()
                        if node.tag.rsplit("}", 1)[-1] == "t"
                    )
                    headings = PlanService._heading_labels(text)
                    if len(headings) >= 2:
                        slide_no = int(re.search(r"(\d+)", name).group(1))
                        matches.append({"slideNo": slide_no, "headings": headings})
        except Exception:
            return []
        return matches

    def matching_plan_slides(self, path: Path | None) -> list[dict[str, Any]]:
        """Retourne les slides PPTX/PPTM contenant au moins 2 rubriques Plan."""
        if not path or path.suffix.casefold() not in {".pptx", ".pptm"}:
            return []
        try:
            stat = path.stat()
            key = (str(path.resolve()).casefold(), stat.st_mtime_ns, stat.st_size)
        except OSError:
            return []
        cached = self._heading_slide_cache.get(key)
        if cached is not None:
            return [dict(item) for item in cached]
        matches: list[dict[str, Any]] = []
        try:
            from pptx import Presentation
            presentation = Presentation(str(path))
            for slide_no, slide in enumerate(presentation.slides, 1):
                text = "\n".join(value for shape in slide.shapes for value in self._shape_text(shape))
                headings = self._heading_labels(text)
                if len(headings) >= 2:
                    matches.append({"slideNo": slide_no, "headings": headings})
        except Exception:
            matches = []
        if not matches:
            matches = self._xml_matching_plan_slides(path)
        self._heading_slide_cache[key] = [dict(item) for item in matches]
        return matches

    @staticmethod
    def _clean_plan_fragment(value: Any) -> str:
        lines = []
        for raw_line in str(value or "").replace("\r", "\n").split("\n"):
            line = re.sub(r"\s+", " ", raw_line).strip(" \t•·▪◦-–—")
            if line:
                lines.append(line)
        return "\n".join(lines)

    def extract_plan_content(
        self, project: str, sub: str, force: bool = False
    ) -> dict[str, Any]:
        """Extrait le texte des seules slides Plan du PPT Teams.

        Cette lecture utilise ``python-pptx`` : PowerPoint n'est jamais ouvert
        et le fichier synchronisé n'est jamais modifié. Aucun chemin local
        n'est renvoyé à l'interface.
        """

        if self.has_no_plan(project, sub):
            return {
                "exists": False,
                "noPlan": True,
                "message": self.no_plan(project, sub)["message"],
                "slides": [],
            }
        path = self.find_source_ppt(project, sub, force=force)
        if not path:
            return {
                "exists": False,
                "message": f"Aucun PPT Teams/OneDrive trouvé pour {sub}.",
                "slides": [],
            }
        detected = self.matching_plan_slides(path)
        if not detected:
            return {
                "exists": True,
                "message": (
                    "Le PPT Teams est détecté, mais aucune page ne contient "
                    "au moins deux rubriques Plan de saisie."
                ),
                "slides": [],
            }
        try:
            stat = path.stat()
            cache_key = (str(path.resolve()).casefold(), stat.st_mtime_ns, stat.st_size)
        except OSError:
            cache_key = (str(path).casefold(), 0, 0)
        cached = self._plan_text_cache.get(cache_key)
        if cached is not None and not force:
            return json.loads(json.dumps(cached, ensure_ascii=False))

        labels = [label for label, _required in PLAN_SLIDE_HEADING_GROUPS]
        try:
            from pptx import Presentation

            presentation = Presentation(str(path))
            extracted: list[dict[str, Any]] = []
            for detected_slide in detected:
                slide_no = int(detected_slide.get("slideNo", 0) or 0)
                if slide_no < 1 or slide_no > len(presentation.slides):
                    continue
                slide = presentation.slides[slide_no - 1]
                sections: dict[str, list[str]] = {label: [] for label in labels}
                other: list[str] = []
                current_heading = ""
                fragments = [
                    self._clean_plan_fragment(value)
                    for shape in slide.shapes
                    for value in self._shape_text(shape)
                ]
                for fragment in (value for value in fragments if value):
                    fragment_lines = fragment.split("\n")
                    remaining_lines: list[str] = []
                    found_heading = False
                    for line in fragment_lines:
                        line_headings = self._heading_labels(line)
                        # Dans le modèle Path Forward, une rubrique est un
                        # libellé court. Une phrase métier contenant les mots
                        # "risk" ou "period" reste donc du contenu.
                        if line_headings and len(slug(line).split("_")) <= 12:
                            current_heading = line_headings[-1]
                            found_heading = True
                        else:
                            remaining_lines.append(line)
                    remaining = self._clean_plan_fragment("\n".join(remaining_lines))
                    if remaining:
                        target = current_heading if current_heading in sections else ""
                        (sections[target] if target else other).append(remaining)
                    elif not found_heading and fragment:
                        (sections[current_heading] if current_heading in sections else other).append(fragment)

                # Retirer les répétitions provenant des titres, pieds de page
                # ou formes PowerPoint dupliquées.
                for heading, values in sections.items():
                    unique: list[str] = []
                    seen: set[str] = set()
                    for value in values:
                        key = slug(value)
                        if key and key not in seen:
                            seen.add(key)
                            unique.append(value)
                    sections[heading] = unique
                unique_other: list[str] = []
                seen_other: set[str] = set()
                for value in other:
                    key = slug(value)
                    if key and key not in seen_other:
                        seen_other.add(key)
                        unique_other.append(value)
                extracted.append({
                    "slideNo": slide_no,
                    "headings": list(detected_slide.get("headings", [])),
                    "sections": sections,
                    "other": unique_other,
                })
        except Exception:
            return {
                "exists": True,
                "message": "Le texte du PPT Teams ne peut pas être lu automatiquement.",
                "slides": [],
            }

        result = {
            "exists": True,
            "fileName": path.name,
            "slideCount": len(extracted),
            "slides": extracted,
        }
        self._plan_text_cache[cache_key] = result
        return json.loads(json.dumps(result, ensure_ascii=False))

    def _master_candidates(self, force: bool = False) -> list[Path]:
        now = time.monotonic()
        cached_at, cached = self._master_candidates_cache
        if not force and cached_at and now - cached_at < 5.0:
            return list(cached)
        candidates: list[Path] = [self.settings.platform_master]
        if self.settings.configured_master:
            candidates.append(self.settings.configured_master)
        candidates.append(self.settings.bundled_master)
        for root in self.settings.data_roots + self.settings.plan_roots:
            candidates.extend([
                root / "Plan De Saisie.pptx",
                root / "plan_de_saisie_ppt" / "Plan De Saisie.pptx",
            ])
        # Recherche ciblée dans les racines connues, avec profondeur limitée.
        for root in self.settings.data_roots:
            if not root.exists() or not root.is_dir():
                continue
            try:
                for current, dirs, files in os.walk(root):
                    dirs[:] = [d for d in dirs if d not in {"_deleted_backup", ".git", "__pycache__"}]
                    if len(Path(current).relative_to(root).parts) > 5:
                        dirs[:] = []
                    for filename in files:
                        low = filename.casefold()
                        if low.endswith((".pptx", ".pptm", ".ppt")) and "plan" in low and "saisie" in low:
                            candidates.append(Path(current) / filename)
            except (OSError, ValueError):
                continue
        result: list[Path] = []
        seen: set[str] = set()
        for candidate in candidates:
            if not candidate.exists() or not candidate.is_file() or candidate.name.startswith("~$"):
                continue
            try:
                key = str(candidate.resolve()).casefold()
            except OSError:
                continue
            if key not in seen:
                seen.add(key)
                result.append(candidate)
        self._master_candidates_cache = (now, result)
        return list(result)

    def _teams_subscope_dirs(self, project: str, sub: str, force: bool = False) -> list[Path]:
        """Résout précisément General / Projet / Sous-scope, sans chemin Windows.

        Les dossiers synchronisés peuvent varier en casse, en espaces ou en
        tirets (par exemple ``Win in  France`` et ``France- Sanijura``). La
        comparaison par ``slug`` garde donc le chemin portable tout en évitant
        qu'un PPT d'un autre sous-scope soit sélectionné par erreur.
        """
        if self.has_no_plan(project, sub):
            return []
        # OneDrive peut terminer la synchronisation après le lancement. La
        # découverte est donc rejouée au premier accès, lors d'une actualisation
        # et périodiquement, même si une ancienne racine existe encore.
        now = time.monotonic()
        configured_roots = list(getattr(self.settings, "root_general_dirs", []))
        current_team_roots = [
            Path(root)
            for root in getattr(self.settings, "team_general_roots", [])
            if Path(root).exists() and Path(root).is_dir()
        ]
        refresh_at = float(getattr(self, "_team_roots_refresh_at", 0.0))
        if force or not current_team_roots or now - refresh_at >= 15.0:
            excel_file = getattr(self.settings, "excel_file", None)
            try:
                discovered = discover_team_general_roots(
                    Path(excel_file) if excel_file else None,
                    extra_roots=current_team_roots + configured_roots,
                )
            except (OSError, TypeError):
                discovered = []
            merged: list[Path] = []
            seen_roots: set[str] = set()
            for candidate in current_team_roots + discovered:
                try:
                    resolved = Path(candidate).resolve()
                    root_key = str(resolved).casefold()
                except OSError:
                    continue
                if root_key not in seen_roots and resolved.exists() and resolved.is_dir():
                    seen_roots.add(root_key)
                    merged.append(resolved)
            previous_keys = {
                str(Path(path).resolve()).casefold()
                for path in getattr(self.settings, "team_general_roots", [])
                if Path(path).exists()
            }
            if {str(path).casefold() for path in merged} != previous_keys:
                self.settings.team_general_roots = merged
                self._source_ppt_files_cache = (0.0, [])
                self._teams_scope_dirs_cache.clear()
                self._teams_scope_ppt_files_cache.clear()
                self._source_ppt_cache.clear()
                for path in merged:
                    if str(path).casefold() not in previous_keys:
                        print(f"[Path Forward] Dossier Teams General détecté/actualisé : {path}")
            self._team_roots_refresh_at = now
        key = (slug(project), slug(sub))
        now = time.monotonic()
        cached_at, cached = self._teams_scope_dirs_cache.get(key, (0.0, []))
        if not force and cached_at and now - cached_at < 15.0:
            return list(cached)

        project_names = {slug(project)}
        requested_sub_slug = slug(sub)
        sub_names = {requested_sub_slug, slug(self.section_name(project, sub))}
        sub_names.update(TEAMS_SUBSCOPE_DIR_ALIASES.get(requested_sub_slug, set()))
        result: list[Path] = []
        seen: set[str] = set()
        for general in getattr(self.settings, "team_general_roots", []):
            try:
                if not general.exists() or not general.is_dir():
                    continue
                # La structure habituelle est General / Projet / Sous-scope,
                # mais Teams peut ajouter un niveau de canal ou d'archive.
                # Parcourir quelques niveaux permet de retrouver le bon
                # dossier sans scanner tout le disque.
                root_depth = len(general.parts)
                for current, dirs, _files in os.walk(general):
                    dirs[:] = [directory for directory in dirs if directory.casefold() not in {
                        "_deleted_backup", ".git", "__pycache__", "node_modules"
                    } and not directory.startswith("~$")]
                    current_path = Path(current)
                    try:
                        relative_depth = len(current_path.parts) - root_depth
                    except Exception:
                        relative_depth = 0
                    if relative_depth >= 8:
                        dirs[:] = []

                    current_slug = slug(current_path.name)
                    try:
                        relative_parts = current_path.relative_to(general).parts
                    except ValueError:
                        relative_parts = current_path.parts
                    ancestors = {slug(part) for part in relative_parts[:-1]}
                    is_subscope = current_slug in sub_names and bool(ancestors & project_names)
                    if is_subscope:
                        resolved = str(current_path.resolve()).casefold()
                        if resolved not in seen:
                            seen.add(resolved)
                            result.append(current_path)
            except OSError:
                continue
        self._teams_scope_dirs_cache[key] = (now, result)
        return list(result)

    def _teams_scope_ppt_files(self, project: str, sub: str, force: bool = False) -> list[Path]:
        """Lit uniquement les PPT du dossier Teams exact du sous-scope.

        Cette passe ciblée est volontairement effectuée avant l'index général
        Teams : elle est plus rapide et empêche une présentation nommée de la
        même manière dans un autre projet d'être retenue.
        """
        key = (slug(project), slug(sub))
        now = time.monotonic()
        cached_at, cached = self._teams_scope_ppt_files_cache.get(key, (0.0, []))
        if not force and cached_at and now - cached_at < 15.0:
            return list(cached)

        found: list[Path] = []
        seen: set[str] = set()
        for root in self._teams_subscope_dirs(project, sub, force=force):
            try:
                for current, dirs, files in os.walk(root):
                    dirs[:] = [
                        directory for directory in dirs
                        if directory.casefold() not in {
                            "_deleted_backup", ".git", "__pycache__", "node_modules",
                            "plan_de_saisie_preview", "plan_de_saisie_ppt_sections", "pathforward_ppt",
                        }
                        and not directory.startswith("~$")
                    ]
                    relative_depth = len(Path(current).relative_to(root).parts)
                    if relative_depth >= 8:
                        dirs[:] = []
                    for filename in files:
                        path = Path(current) / filename
                        if path.name.startswith("~$") or path.suffix.casefold() not in PPT_EXTENSIONS:
                            continue
                        resolved = str(path.resolve()).casefold()
                        if resolved not in seen:
                            seen.add(resolved)
                            found.append(path)
            except (OSError, ValueError):
                continue
        self._teams_scope_ppt_files_cache[key] = (now, found)
        return list(found)

    def _public_source_location(self, path: Path | None) -> str:
        """Retourne uniquement le chemin relatif Teams, jamais le profil Windows."""
        if not path:
            return ""
        for general in getattr(self.settings, "team_general_roots", []):
            try:
                relative = path.parent.resolve().relative_to(general.resolve())
                return " / ".join(relative.parts)
            except (OSError, ValueError):
                continue
        return "Plateforme locale"

    def _source_ppt_files(self, force: bool = False) -> list[Path]:
        """Indexe les PPT présents dans les racines Teams/OneDrive connues.

        L'index est construit à la demande et conservé quelques secondes. Il ne
        doit jamais être reconstruit au simple rafraîchissement de l'écran.
        """
        now = time.monotonic()
        cached_at, cached = self._source_ppt_files_cache
        if not force and cached_at and now - cached_at < 15.0:
            return list(cached)

        explicit_roots = {
            str(path.resolve()).casefold()
            for path in getattr(self.settings, "root_general_dirs", [])
            if path.exists() and path.is_dir()
        }

        # Chaque racine a une profondeur indépendante. La racine Automatisation
        # est parcourue en profondeur (Projet/Sous-projet/archives/*.pptx),
        # tandis que les parents Teams/OneDrive ne sont parcourus que sur
        # quelques niveaux pour ne pas ralentir le lancement de l'application.
        root_specs: dict[str, tuple[Path, int]] = {}

        def add_root(value: Path, max_depth: int) -> None:
            try:
                root = Path(value)
                if not root.exists() or not root.is_dir():
                    return
                key = str(root.resolve()).casefold()
                previous = root_specs.get(key)
                if previous is None or max_depth > previous[1]:
                    root_specs[key] = (root, max_depth)
            except (OSError, TypeError):
                return

        for root in self.settings.plan_roots:
            add_root(root, 8)

        excel_file = getattr(self.settings, "excel_file", None)
        excel_parent: Path | None = None
        if excel_file:
            try:
                excel_parent = Path(excel_file).parent
            except (OSError, TypeError):
                excel_parent = None

        for root in self.settings.data_roots:
            try:
                root_key = str(root.resolve()).casefold()
                text = str(root).casefold()
                known_root = any(token in text for token in (
                    "onedrive", "teams", "sharepoint", "automatisation", "automation",
                    "path forward", "plateforme", "plan de saisie",
                ))
                broad_sync_root = any(token in text for token in ("onedrive", "teams", "sharepoint"))
                # Quand le fichier Excel a été localisé, sa racine est plus
                # précise qu'une racine OneDrive entière. Les anciens dossiers
                # de plans restent couverts par plan_roots/platform_dir.
                if excel_parent and broad_sync_root and root != self.settings.platform_dir and root_key not in explicit_roots:
                    continue
                if root_key in explicit_roots or root == self.settings.platform_dir or known_root:
                    add_root(root, 8)
            except OSError:
                continue

        # Les racines configurées explicitement restent prioritaires, même si
        # leur nom ne contient pas Teams/OneDrive/Automatisation.
        for root in getattr(self.settings, "root_general_dirs", []):
            add_root(root, 10)

        # Le canal Teams « General » détecté à côté d'Automatisation contient
        # les dossiers/canaux synchronisés. Il est parcouru plus profondément
        # pour atteindre Projet/Sous-projet/archives/*.pptx.
        for root in getattr(self.settings, "team_general_roots", []):
            add_root(root, 14)

        # Le chemin réel du classeur officiel est le point d'entrée portable :
        # aucun chemin personnel n'est nécessaire dans le code.
        if excel_parent:
            try:
                add_root(excel_parent, 12)
                for level, parent in enumerate(excel_parent.parents):
                    if level == 0:
                        add_root(parent, 4)
                    elif level == 1:
                        add_root(parent, 3)
                    elif level == 2:
                        add_root(parent, 2)
                    else:
                        break
            except (OSError, TypeError):
                pass

        roots = list(root_specs.values())

        found: list[Path] = []
        seen: set[str] = set()
        for root, max_depth in roots:
            try:
                for current, dirs, files in os.walk(root):
                    dirs[:] = [directory for directory in dirs if directory.casefold() not in {
                        "_deleted_backup", ".git", "__pycache__", "node_modules",
                        "plan_de_saisie_preview", "plan_de_saisie_ppt_sections", "pathforward_ppt",
                    } and not directory.startswith("~$")]
                    try:
                        relative_depth = len(Path(current).relative_to(root).parts)
                    except ValueError:
                        continue
                    if relative_depth >= max_depth:
                        dirs[:] = []
                    for filename in files:
                        path = Path(current) / filename
                        if path.name.startswith("~$") or path.suffix.casefold() not in PPT_EXTENSIONS:
                            continue
                        try:
                            key = str(path.resolve()).casefold()
                        except OSError:
                            continue
                        if key not in seen:
                            seen.add(key)
                            found.append(path)
            except OSError:
                continue
        self._source_ppt_files_cache = (now, found)
        return list(found)

    def find_source_ppt(self, project: str, sub: str, force: bool = False) -> Path | None:
        """Retourne le PPT Teams/OneDrive correspondant au sous-scope."""
        # Blocage absolu avant même la consultation du cache de recherche :
        # ROE/WCA ne peuvent donc jamais récupérer Germany, Morocco ou un autre
        # PPT trouvé précédemment.
        if self.has_no_plan(project, sub):
            return None
        key = (slug(project), slug(sub))
        now = time.monotonic()
        cached_at, cached = self._source_ppt_cache.get(key, (0.0, None))
        if not force and cached_at and now - cached_at < 15.0:
            if cached is None or cached.exists():
                return cached

        project_slug = slug(project)
        sub_slug = slug(sub)
        section_slug = slug(self.section_name(project, sub))
        aggregate_section = self.is_master_aggregate_section(project, sub)
        ranked: list[tuple[int, Path]] = []
        # Si le dossier Teams exact existe, il est la source autoritaire :
        # General / Projet / Sous-scope. Une recherche large n'est utilisée
        # qu'en secours pour les anciennes installations sans cette structure.
        scoped_files = self._teams_scope_ppt_files(project, sub, force=force)
        scoped_search = bool(scoped_files)
        if scoped_files:
            source_files = scoped_files
        else:
            all_source_files = self._source_ppt_files(force=force)
            team_roots = [
                Path(root)
                for root in getattr(self.settings, "team_general_roots", [])
                if root.exists() and root.is_dir()
            ]

            def is_under_team_root(path: Path) -> bool:
                if not team_roots:
                    # Sans racine General validée, aucun fichier local ne doit
                    # être présenté comme un PPT Teams/OneDrive.
                    return False
                try:
                    resolved = path.resolve()
                    return any(resolved.is_relative_to(root.resolve()) for root in team_roots)
                except (OSError, ValueError):
                    return False

            # Si General est détecté, ne jamais prendre un PPT de platform_data
            # ou d'une ancienne preview comme s'il venait de Teams.
            source_files = [path for path in all_source_files if is_under_team_root(path)]
        for path in source_files:
            stem_slug = slug(path.stem)
            parent_slug = slug(path.parent.name)
            full_slug = slug(str(path.parent))
            parent_parts = [slug(part) for part in path.parent.parts]
            if aggregate_section and parent_slug != project_slug:
                # Un PPT placé dans France-Sanijura ou HR ne représente pas
                # l'agrégat WIN IN FRANCE. Seul un PPT directement placé dans
                # le dossier projet peut être sa source Teams.
                continue
            if stem_slug in {"plan_de_saisie", "plan_de_saisie_global", "plan_de_saisie_master"} and parent_slug != sub_slug:
                continue
            score = 0
            if stem_slug == sub_slug:
                score += 1500
            elif sub_slug and sub_slug in stem_slug:
                score += 1100
            if parent_slug == sub_slug:
                score += 1000
            elif sub_slug and sub_slug in parent_slug:
                score += 650
            # Le PPT peut être rangé dans un niveau intermédiaire :
            # Projet/Sous-projet/Archives/plan.pptx. Vérifier tous les niveaux
            # du chemin permet de retrouver le bon fichier sans exiger un nom
            # particulier pour le dossier « Archives ».
            if sub_slug and sub_slug in parent_parts:
                score += 850
            elif sub_slug and any(sub_slug in part or part in sub_slug for part in parent_parts if part):
                score += 450
            if section_slug and stem_slug == section_slug:
                score += 700
            elif section_slug and section_slug in stem_slug:
                score += 350
            if project_slug and project_slug in full_slug:
                score += 180
            if project_slug and project_slug in parent_parts:
                score += 180
            if "plan_de_saisie" in full_slug or ("plan" in full_slug and "saisie" in full_slug):
                score += 120
            if "automatisation" in full_slug or "automation" in full_slug:
                score += 60
            if path.suffix.casefold() in {".pptx", ".pptm"}:
                score += 10
            if scoped_search:
                # Le fichier se trouve déjà dans le dossier Teams exact résolu
                # pour ce sous-scope (y compris France JD → Jacob Delafon).
                score += 2000
            if score:
                ranked.append((score, path))

        selected: Path | None = None
        def source_sort(item: tuple[int, Path]):
            try:
                modified = item[1].stat().st_mtime_ns
            except OSError:
                modified = 0
            return item[0], modified

        fallback: Path | None = None
        for _score, path in sorted(ranked, key=source_sort, reverse=True):
            # En recherche large, un simple PPT contenant les bonnes rubriques
            # ne suffit pas : le nom ou le chemin doit aussi correspondre au
            # sous-projet. Cela empêche France JD d'être utilisé pour Germany.
            if _score < 700:
                continue
            # Un master global complet ne peut jamais devenir le PPT d'un sous-scope.
            if path.suffix.casefold() in {".pptx", ".pptm"} and self._is_full_master(path):
                continue
            if fallback is None and _score >= 700:
                fallback = path
            # Parmi les PPT trouvés dans le canal Teams du sous-projet, donner
            # la priorité à celui qui contient réellement les rubriques Plan
            # de saisie. La lecture est faite avec python-pptx, sans ouvrir
            # PowerPoint ni modifier les fichiers synchronisés.
            if self.matching_plan_slides(path):
                selected = path
                break
        # Une recherche large ne doit pas retenir un PPT vaguement ressemblant
        # (par exemple celui d'un autre sous-scope ou une copie plateforme).
        selected = selected or fallback
        self._source_ppt_cache[key] = (now, selected)
        return selected

    def source_ppt_info(self, project: str, sub: str) -> dict[str, Any]:
        path = self.find_source_ppt(project, sub)
        return {
            "exists": bool(path),
            "fileName": path.name if path else "",
            "slideCount": self._slide_count(path) if path else None,
            "sourceLocation": self._public_source_location(path),
        }

    def find_full_master(self, force: bool = False) -> Path | None:
        candidates = self._master_candidates(force=force)
        valid = [path for path in candidates if self._is_full_master(path)]
        if not valid:
            return None
        valid.sort(key=lambda path: (
            path == self.settings.platform_master,
            path == self.settings.bundled_master,
            path.name.casefold() == "plan de saisie.pptx",
            path.stat().st_mtime if path.exists() else 0,
        ), reverse=True)
        return valid[0]

    def install_bundled_master(self) -> None:
        """Installe le master livré avec l'application seulement s'il est réellement complet."""
        if self.settings.platform_master.exists():
            return
        bundled = self.settings.bundled_master
        if not bundled.exists():
            return
        if not self._is_full_master(bundled):
            print("[PLAN] Le master bundled_assets est présent mais incomplet : copie ignorée.")
            return
        self.settings.platform_master.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(bundled, self.settings.platform_master)
        print(f"[PLAN] Master bundled copié vers platform_data : {self.settings.platform_master.name}")

    def master_info(self, project: str, sub: str) -> dict[str, Any]:
        section, first, last = self.section_range(project, sub)
        if self.has_no_plan(project, sub):
            return {
                "exists": False,
                "complete": False,
                "sourceExists": False,
                "platformExists": self.settings.platform_master.exists(),
                "fileName": "",
                "slideCount": 0,
                "requiredSlides": self.required_master_slides(),
                "section": section,
                "firstSlide": first,
                "lastSlide": last,
                "noPlan": True,
                "message": self.no_plan(project, sub)["message"],
            }
        candidates = self._master_candidates()
        existing = next((path for path in candidates if path.exists()), None)
        full = self.find_full_master()
        count = self._slide_count(existing) if existing else None
        message = ""
        if not full:
            message = (
                "Le master global Plan De Saisie est introuvable ou incomplet. "
                f"Il doit contenir au moins {self.required_master_slides()} slides. "
                "Importez le vrai master global avec « Remplacer master »."
            )
        return {
            "exists": bool(existing),
            "complete": bool(full),
            "sourceExists": bool(existing),
            "platformExists": self.settings.platform_master.exists(),
            "fileName": existing.name if existing else "Plan De Saisie.pptx",
            "slideCount": count,
            "requiredSlides": self.required_master_slides(),
            "section": section,
            "firstSlide": first,
            "lastSlide": last,
            "message": message,
        }

    def replace_master(self, filename: str, content: bytes) -> Path:
        suffix = Path(filename).suffix.casefold()
        if suffix not in PPT_EXTENSIONS:
            raise ValueError("Seuls les fichiers PowerPoint .ppt ou .pptx sont acceptés.")
        temp = self.settings.platform_master.with_suffix(".uploading" + suffix)
        temp.parent.mkdir(parents=True, exist_ok=True)
        temp.write_bytes(content)
        try:
            count = self._slide_count(temp, allow_com=True)
            if not count or count < self.required_master_slides():
                raise ValueError(
                    f"Ce fichier contient {count or 'un nombre de'} slides. "
                    f"Le master global doit en contenir au moins {self.required_master_slides()} ; "
                    "un PPT de sous-scope de 4 slides n'est pas accepté."
                )
            self.settings.platform_master.parent.mkdir(parents=True, exist_ok=True)
            if self.settings.platform_master.exists():
                trash = self.settings.deleted_dir / "master_plan_de_saisie"
                trash.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                shutil.move(str(self.settings.platform_master), str(trash / f"Plan_De_Saisie__{stamp}.pptx"))
            shutil.copy2(temp, self.settings.platform_master)
            self.clear_all_caches()
            return self.settings.platform_master
        finally:
            try:
                temp.unlink()
            except OSError:
                pass

    # ---------- Mapping des sections ----------
    @staticmethod
    def is_all(project: str, sub: str) -> bool:
        return slug(project) == "all" or slug(sub) in {"all", "consolidation", "consolidated", "global", "overview"}

    @staticmethod
    def is_no_plan_subscope(sub: str) -> bool:
        """Sous-scopes Excel connus qui ne possèdent aucun Plan de saisie."""
        normalized = slug(sub)
        return normalized in NO_PLAN_SUBSCOPE_SLUGS or normalized.replace("_", "") in NO_PLAN_SUBSCOPE_SLUGS

    @classmethod
    def has_no_plan(cls, project: str, sub: str) -> bool:
        """Règle prioritaire, appliquée avant Teams, cache et master."""
        return cls.is_all(project, sub) or cls.is_no_plan_subscope(sub)

    @staticmethod
    def section_name(project: str, sub: str) -> str:
        if PlanService.is_all(project, sub):
            return "ALL"
        normalized = slug(sub)
        return PLAN_SECTION_ALIASES.get(normalized, sub)

    def section_range(self, project: str, sub: str) -> tuple[str, int | None, int | None]:
        section = self.section_name(project, sub)
        first_last = PLAN_FIXED_RANGES.get(section)
        if first_last:
            return section, first_last[0], first_last[1]
        section_slug = slug(section)
        for name, value in PLAN_FIXED_RANGES.items():
            if slug(name) == section_slug or section_slug in slug(name) or slug(name) in section_slug:
                return name, value[0], value[1]
        return section, None, None

    def is_master_aggregate_section(self, project: str, sub: str) -> bool:
        """Retourne vrai pour un sous-scope qui représente l'agrégat du projet.

        ``WIN IN FRANCE`` peut apparaître comme feuille Excel, alors que Teams
        ne contient que les sous-dossiers dédiés comme France-Sanijura ou HR.
        Une ancienne preview locale ne doit pas être prise pour sa source Teams.
        """
        sub_slug = slug(sub)
        _section, first, last = self.section_range(project, sub)
        # La plupart des sous-scopes ont un nom identique à leur section PPT
        # normalisée. Le seul signal fiable d'un agrégat est que le sous-scope
        # porte le même nom que le projet racine, comme WIN IN FRANCE.
        return bool(first and last and sub_slug == slug(project))

    def _master_section_slides(self, project: str, sub: str) -> tuple[Path | None, list[dict[str, Any]]]:
        """Retourne les pages d'un sous-scope dans le vrai master global.

        Un master n'est accepté que s'il est complet (au moins 37 slides). Les
        rubriques sont d'abord contrôlées dans son texte. Si elles sont des
        images ou des objets non lisibles, la plage fixe du master validé reste
        une source sûre : elle correspond au sommaire 37 slides fourni par
        l'utilisateur, et ne s'applique jamais à un PPT Teams de sous-scope.
        """
        if self.has_no_plan(project, sub):
            return None, []
        _section, first, last = self.section_range(project, sub)
        master = self.find_full_master()
        if not master or first is None or last is None:
            return master, []
        total = self._slide_count(master)
        if not total or first < 1 or last > total:
            return master, []

        matches = [
            item for item in self.matching_plan_slides(master)
            if first <= int(item["slideNo"]) <= last
        ]
        if matches:
            return master, matches
        return master, [
            {"slideNo": slide_no, "headings": [], "fromValidatedMasterRange": True}
            for slide_no in range(first, last + 1)
        ]

    def _master_fallback_data(
        self,
        project: str,
        sub: str,
        section: str,
        first: int | None,
        last: int | None,
        master: Path,
        master_detected: list[dict[str, Any]],
        source_ppt: Path | None = None,
    ) -> dict[str, Any]:
        """Construit une réponse legacy pour un appel explicite uniquement.

        Cette méthode est conservée pour compatibilité avec d'anciens appels,
        mais ``slides()`` ne l'appelle plus : le master global ne doit jamais
        devenir une source automatique lorsque Teams est absent ou incomplet.
        """
        numbers = ", ".join(str(item["slideNo"]) for item in master_detected)
        try:
            updated = datetime.fromtimestamp(master.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        except OSError:
            updated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if source_ppt:
            reason = (
                f"PPT Teams détecté ({source_ppt.name}), mais aucune page ne contient "
                "au moins deux rubriques Plan de saisie."
            )
        else:
            reason = "Aucun PPT Plan de saisie exploitable n'a été trouvé dans Teams/OneDrive."
        return {
            "cacheVersion": PLAN_CACHE_VERSION,
            "section": section,
            "sectionRequested": section,
            "firstSlide": first,
            "lastSlide": last,
            "pptName": master.name,
            "sourcePptName": source_ppt.name if source_ppt else "",
            "sourcePptLocation": self._public_source_location(source_ppt),
            "slideCount": len(master_detected),
            "sourceSlideCount": self._slide_count(master),
            "sourceLocation": self._public_source_location(master),
            "detectedSlides": master_detected,
            "updated": updated,
            "fromCache": False,
            "sourceMode": "master",
            "message": (
                f"{reason} Master global validé utilisé comme secours : "
                f"{len(master_detected)} page(s) pour {section} (slides {numbers}). "
                "Les pages seront préparées depuis le master global."
            ),
            "slides": [],
        }

    def no_plan(self, project: str, sub: str) -> dict[str, Any]:
        section, first, last = self.section_range(project, sub)
        if self.is_no_plan_subscope(sub):
            message = (
                f"Pas de Plan de saisie pour {sub.strip() or section} : "
                "ROE et WCA sont rattachés à Morocco et ne possèdent aucun "
                "Plan de saisie dédié. Aucun PPT Teams, cache ou master n'est utilisé."
            )
        else:
            message = "Pas de Plan de saisie dédié pour All car c’est une consolidation globale."
        return {
            "cacheVersion": PLAN_CACHE_VERSION,
            "section": section,
            "sectionRequested": section,
            "firstSlide": first,
            "lastSlide": last,
            "pptName": "",
            "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "fromCache": False,
            "noPlan": True,
            "sourceMode": "none",
            "sourceOrigin": "none",
            "detectedSlides": [],
            "slideCount": 0,
            "message": message,
            "slides": [],
        }

    # ---------- Images et cache ----------
    def _scope_dirs(self, project: str, sub: str, force: bool = False) -> list[Path]:
        if self.has_no_plan(project, sub):
            return []
        project_slug, sub_slug = slug(project), slug(sub)
        key = (project_slug, sub_slug)
        now = time.monotonic()
        cached_at, cached = self._scope_dirs_cache.get(key, (0.0, []))
        if not force and cached_at and now - cached_at < self._scan_cache_ttl:
            return list(cached)
        candidates: list[Path] = []
        for base in self.settings.plan_roots:
            candidates.extend([
                base / project / sub,
                base / project / safe_filename(sub),
                base / sub,
                base / safe_filename(sub),
            ])
            if base.exists() and base.is_dir():
                try:
                    if any(
                        path.is_file() and path.suffix.casefold() in IMAGE_EXTENSIONS
                        and sub_slug in slug(path.stem)
                        for path in base.iterdir()
                    ):
                        candidates.append(base)
                    for current, dirs, _files in os.walk(base):
                        dirs[:] = [d for d in dirs if d not in {"_deleted_backup", ".git", "__pycache__"}]
                        relative_depth = len(Path(current).relative_to(base).parts)
                        if relative_depth > 4:
                            dirs[:] = []
                            continue
                        current_path = Path(current)
                        current_slug = slug(current_path.name)
                        if current_slug == sub_slug or (sub_slug and (sub_slug in current_slug or current_slug in sub_slug)):
                            parent_slug = slug(current_path.parent.name)
                            generic_parent = parent_slug in {"plan_de_saisie", "plan_de_saisie_preview", "plans", "images"}
                            if generic_parent or parent_slug == project_slug or project_slug in parent_slug or project_slug in {"", "all"}:
                                candidates.append(current_path)
                except (OSError, ValueError):
                    continue
        result: list[Path] = []
        seen: set[str] = set()
        for path in candidates:
            try:
                if path.exists() and path.is_dir():
                    key = str(path.resolve()).casefold()
                    if key not in seen:
                        seen.add(key)
                        result.append(path)
            except OSError:
                continue
        self._scope_dirs_cache[key] = (now, result)
        return list(result)

    def _all_images(self, project: str, sub: str, force: bool = False) -> list[Path]:
        if self.has_no_plan(project, sub):
            return []
        key = (slug(project), slug(sub))
        now = time.monotonic()
        cached_at, cached = self._image_scan_cache.get(key, (0.0, []))
        if not force and cached_at and now - cached_at < self._scan_cache_ttl:
            return list(cached)
        images: list[Path] = []
        for directory in self._scope_dirs(project, sub, force=force):
            try:
                images.extend(path for path in directory.iterdir() if path.is_file() and path.suffix.casefold() in IMAGE_EXTENSIONS and not path.name.startswith("~$"))
            except OSError:
                continue
        unique: list[Path] = []
        seen: set[str] = set()
        for image in images:
            try:
                key = str(image.resolve()).casefold()
            except OSError:
                continue
            if key not in seen:
                seen.add(key)
                unique.append(image)
        sub_slug = slug(sub)
        def sort_key(path: Path):
            try:
                modified = path.stat().st_mtime_ns
            except OSError:
                modified = 0
            return sub_slug in slug(path.stem), modified

        unique.sort(key=sort_key, reverse=True)
        self._image_scan_cache[key] = (now, unique)
        return list(unique)

    def list_images(self, project: str, sub: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for path in self._all_images(project, sub):
            try:
                result.append(file_metadata(path))
            except OSError:
                continue
        return result

    def find_image(self, project: str, sub: str, filename: str | None = None) -> Path | None:
        images = self._all_images(project, sub)
        if filename:
            wanted = Path(filename).name
            for image in images:
                if image.name == wanted:
                    return image
            return None
        return images[0] if images else None

    def _cache_dir(self, project: str, sub: str, create: bool = False) -> Path:
        directory = self.settings.preview_dir / f"{safe_filename(self.section_name(project, sub))}__{safe_filename(sub)}"
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _manifest_path(self, project: str, sub: str, create: bool = False) -> Path:
        return self._cache_dir(project, sub, create=create) / "manifest.json"

    @staticmethod
    def _public_manifest(data: dict[str, Any]) -> dict[str, Any]:
        result = dict(data)
        result["slides"] = [{k: v for k, v in slide.items() if k != "sourcePath"} for slide in data.get("slides", [])]
        return result

    def _read_manifest(self, project: str, sub: str) -> dict[str, Any] | None:
        if self.has_no_plan(project, sub):
            return None
        path = self._manifest_path(project, sub)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("cacheVersion") != PLAN_CACHE_VERSION:
                return None
            if data.get("projectSlug") != slug(project) or data.get("subSlug") != slug(sub):
                return None
            slides = [slide for slide in data.get("slides", []) if slide.get("sourcePath") and Path(slide["sourcePath"]).exists()]
            if not slides:
                return None
            data["slides"] = slides
            data["fromCache"] = True
            return data
        except (OSError, ValueError, TypeError):
            return None

    @staticmethod
    def _shape_picture_candidates(shape: Any) -> list[tuple[int, bytes, str]]:
        """Retourne les images embarquées d'une forme ou d'un groupe PPTX."""

        candidates: list[tuple[int, bytes, str]] = []
        try:
            image = getattr(shape, "image", None)
            if image is not None:
                blob = bytes(image.blob)
                extension = str(getattr(image, "ext", "") or "").casefold()
                area = max(
                    1,
                    int(getattr(shape, "width", 0) or 0)
                    * int(getattr(shape, "height", 0) or 0),
                )
                if blob:
                    candidates.append((area, blob, extension))
        except Exception:
            pass
        try:
            nested = getattr(shape, "shapes", None)
            if nested is not None:
                for child in nested:
                    candidates.extend(PlanService._shape_picture_candidates(child))
        except Exception:
            pass
        return candidates

    def analysis_image_paths(
        self, project: str, sub: str, max_images: int = 4
    ) -> list[Path]:
        """Fournit des visuels du Plan à l'assistant, sans lancer PowerPoint.

        Une preview complète déjà créée est prioritaire. À défaut, seules les
        grandes images intégrées aux pages Plan du PPT Teams exact sont
        extraites avec python-pptx dans un cache interne. Aucun chemin n'est
        renvoyé au navigateur.
        """

        if self.has_no_plan(project, sub):
            return []
        try:
            limit = max(1, min(6, int(max_images)))
        except (TypeError, ValueError):
            limit = 4

        # La présence d'un PPT Teams exact reste obligatoire. Ainsi une
        # ancienne preview locale ou issue du master ne peut pas être envoyée
        # comme si elle représentait le sous-projet courant.
        source = self.find_source_ppt(project, sub, force=False)
        if not source or source.suffix.casefold() not in {".pptx", ".pptm"}:
            return []
        detected = self.matching_plan_slides(source)
        if not detected:
            return []

        manifest = self._read_manifest(project, sub)
        detected_numbers = [int(item.get("slideNo", 0) or 0) for item in detected]
        manifest_numbers = [
            int(item.get("slideNo", 0) or 0)
            for item in (manifest or {}).get("detectedSlides", [])
        ]
        manifest_matches_source = bool(
            manifest
            and manifest.get("sourceMode") in {"powerpoint", "teams"}
            and str(manifest.get("sourcePptName") or manifest.get("pptName") or "")
            == source.name
            and manifest_numbers == detected_numbers
        )
        previews: list[Path] = []
        seen: set[str] = set()
        for slide in (manifest or {}).get("slides", []) if manifest_matches_source else []:
            try:
                path = Path(str(slide.get("sourcePath", "")))
                key = str(path.resolve()).casefold()
                if (
                    path.is_file()
                    and path.suffix.casefold() in {".png", ".jpg", ".jpeg", ".webp"}
                    and key not in seen
                ):
                    previews.append(path)
                    seen.add(key)
            except (OSError, TypeError, ValueError):
                continue
            if len(previews) >= limit:
                return previews
        if previews:
            return previews
        try:
            stat = source.stat()
            signature = hashlib.sha256(
                f"{source.resolve()}|{stat.st_mtime_ns}|{stat.st_size}".encode(
                    "utf-8", errors="replace"
                )
            ).hexdigest()[:16]
            from pptx import Presentation

            presentation = Presentation(str(source))
        except Exception:
            return []

        supported = {"png": ".png", "jpg": ".jpg", "jpeg": ".jpg", "webp": ".webp"}
        candidates: list[tuple[int, int, int, bytes, str]] = []
        for detected_slide in detected:
            try:
                slide_no = int(detected_slide.get("slideNo", 0) or 0)
                if slide_no < 1 or slide_no > len(presentation.slides):
                    continue
                slide = presentation.slides[slide_no - 1]
                for shape in slide.shapes:
                    for area, blob, extension in self._shape_picture_candidates(shape):
                        suffix = supported.get(extension)
                        if suffix:
                            candidates.append((area, len(blob), slide_no, blob, suffix))
            except Exception:
                continue
        if not candidates:
            return []

        # Les grands visuels métier sont prioritaires sur les petits logos.
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        cache_dir = (
            self.settings.platform_dir
            / "ai_cache"
            / "plan_visuals"
            / f"{safe_filename(sub)}__{signature}"
        )
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return []

        result: list[Path] = []
        blob_seen: set[str] = set()
        for _area, _size, slide_no, blob, suffix in candidates:
            digest = hashlib.sha256(blob).hexdigest()[:16]
            if digest in blob_seen:
                continue
            blob_seen.add(digest)
            destination = cache_dir / f"slide_{slide_no:03d}_{digest}{suffix}"
            try:
                if not destination.exists():
                    destination.write_bytes(blob)
                result.append(destination)
            except OSError:
                continue
            if len(result) >= limit:
                break
        return result

    def _write_manifest(
        self,
        project: str,
        sub: str,
        images: list[Path],
        mode: str = "images",
        ppt_name: str = "",
        slide_numbers: list[int] | None = None,
        detected_slides: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if self.has_no_plan(project, sub):
            raise RuntimeError(self.no_plan(project, sub)["message"])
        section, first, last = self.section_range(project, sub)
        updated = datetime.fromtimestamp(max(path.stat().st_mtime for path in images)).strftime("%Y-%m-%d %H:%M:%S")
        numbers = list(slide_numbers or [])
        if len(numbers) != len(images):
            numbers = list(range(1, len(images) + 1))
        slides = []
        for index, path in enumerate(images, 1):
            ppt_slide_no = numbers[index - 1]
            title = path.stem.replace("_", " ").replace("-", " ").strip() or f"Plan de saisie {index}"
            if slide_numbers:
                title = f"Slide PPT {ppt_slide_no}"
            slides.append({
                "index": index,
                "total": len(images),
                "pptSlideNo": ppt_slide_no,
                "file": path.name,
                "title": title,
                "sourcePath": str(path),
            })
        data = {
            "cacheVersion": PLAN_CACHE_VERSION,
            "projectSlug": slug(project),
            "subSlug": slug(sub),
            "section": section,
            "sectionRequested": section,
            "firstSlide": first,
            "lastSlide": last,
            "pptName": ppt_name or ("Images Plan de saisie" if mode == "images" else "Plan De Saisie.pptx"),
            "updated": updated,
            "fromCache": mode == "images",
            "sourceMode": mode,
            "headingFiltered": bool(detected_slides),
            "detectedSlides": [dict(item) for item in (detected_slides or [])],
            "slides": slides,
        }
        manifest = self._manifest_path(project, sub, create=True)
        manifest.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return data

    def slides(self, project: str, sub: str, refresh: bool = False) -> dict[str, Any]:
        # Cette vérification précède volontairement manifeste, cache, Teams et
        # master. Elle garantit que ROE/WCA restent toujours sans plan.
        if self.has_no_plan(project, sub):
            return self.no_plan(project, sub)
        section, first, last = self.section_range(project, sub)
        cached = self._read_manifest(project, sub)

        # Source automatique stricte : uniquement Teams/OneDrive, dans le
        # dossier exact General / Projet / Sous-scope. Une copie locale, une
        # ancienne image ou le master ne peut pas être annoncée comme Teams.
        candidate = self.find_source_ppt(project, sub, force=refresh)
        source_ppt = candidate
        detected = self.matching_plan_slides(candidate) if candidate else []
        try:
            source_mtime_ns = int(source_ppt.stat().st_mtime_ns) if source_ppt else 0
        except OSError:
            source_mtime_ns = 0

        detected_numbers = [int(item["slideNo"]) for item in detected]
        cached_numbers = [
            int(item.get("slideNo", 0))
            for item in (cached or {}).get("detectedSlides", [])
            if str(item.get("slideNo", "")).isdigit()
        ]

        # Une preview déjà importée reste instantanée seulement si elle
        # correspond encore au PPT Teams courant. Un cache créé après une
        # modification locale explicite reste également visible.
        same_source = False
        if cached and cached.get("slides") and not refresh:
            cached_mode = cached.get("sourceMode")
            same_source = bool(
                source_ppt
                and detected
                and cached_mode in {"powerpoint", "teams"}
                and cached.get("sourcePptName", cached.get("pptName")) == source_ppt.name
                and cached_numbers == detected_numbers
                and (
                    cached_mode == "powerpoint"
                    or int(cached.get("sourcePptMtimeNs", 0) or 0) == source_mtime_ns
                )
            )
            if same_source:
                return self._public_manifest(cached)

        # Après un import explicite, afficher directement le cache filtré. Un
        # clic sur « Actualiser preview » permet de relancer la détection.
        if (
            detected
            and cached
            and cached.get("headingFiltered")
            and cached_numbers == detected_numbers
            and not refresh
            and same_source
        ):
            return self._public_manifest(cached)

        if source_ppt:
            try:
                updated = datetime.fromtimestamp(source_ppt.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            except OSError:
                updated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if detected:
                numbers = ", ".join(str(item["slideNo"]) for item in detected)
                return {
                    "cacheVersion": PLAN_CACHE_VERSION,
                    "section": section,
                    "sectionRequested": section,
                    "firstSlide": first,
                    "lastSlide": last,
                    "pptName": source_ppt.name,
                    "slideCount": len(detected),
                    "sourceSlideCount": self._slide_count(source_ppt),
                    "sourceLocation": self._public_source_location(source_ppt),
                    "sourceOrigin": "teams",
                    "sourcePptMtimeNs": source_mtime_ns,
                    "detectedSlides": detected,
                    "updated": updated,
                    "fromCache": False,
                    "sourceMode": "ppt",
                    "message": (
                        f"{len(detected)} page(s) retenue(s) dans le PPT (slides {numbers}) : "
                        "au moins deux rubriques Plan de saisie ont été trouvées. "
                        "Cliquez sur « Importer les pages détectées » pour les afficher."
                    ),
                    "slides": [],
                }
            # Un PPT sans les rubriques demandées reste ouvrable, mais il ne
            # sera jamais importé automatiquement avec toutes ses pages.
            if source_ppt.suffix.casefold() == ".ppt":
                message = (
                    "PPT .ppt détecté. Le filtrage automatique du texte nécessite un fichier .pptx ; "
                    "ouvrez-le puis enregistrez-le en .pptx."
                )
            else:
                message = (
                    "PPT détecté, mais aucune page ne contient au moins deux rubriques "
                    "Objectives / Accomplishments / Key Risks & Issues / Goals for Next Period."
                )
            return {
                "cacheVersion": PLAN_CACHE_VERSION,
                "section": section,
                "sectionRequested": section,
                "firstSlide": first,
                "lastSlide": last,
                "pptName": source_ppt.name,
                "slideCount": self._slide_count(source_ppt),
                "sourceLocation": self._public_source_location(source_ppt),
                "sourceOrigin": "teams",
                "sourcePptMtimeNs": source_mtime_ns,
                "updated": updated,
                "fromCache": False,
                "sourceMode": "ppt",
                "message": message,
                "detectedSlides": [],
                "slides": [],
            }
        team_roots_found = any(
            Path(root).exists() and Path(root).is_dir()
            for root in getattr(self.settings, "team_general_roots", [])
        )
        if team_roots_found:
            parent_hint = " (rattaché à Morocco)" if slug(sub) in {"roe", "wca"} else ""
            missing_message = (
                f"Pas de Plan de saisie pour « {sub}{parent_hint} » : aucun PPT Teams/OneDrive "
                "portant ce sous-projet n'a été trouvé. "
                "Vérifiez que le fichier .pptx est synchronisé dans le dossier exact "
                "General / Projet / Sous-projet. Aucun master ni PPT local n'a été utilisé."
            )
        else:
            missing_message = (
                "Pas de Plan de saisie : le dossier Teams/OneDrive "
                "« Path forward - WIN AS ONE - General » "
                "n'a pas été détecté sur cette machine. Vérifiez la synchronisation "
                "OneDrive. Aucun master ni PPT local n'a été utilisé."
            )
        return {
            "cacheVersion": PLAN_CACHE_VERSION,
            "section": section,
            "sectionRequested": section,
            "firstSlide": first,
            "lastSlide": last,
            "pptName": "",
            "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "fromCache": False,
            "sourceMode": "none",
            "message": missing_message,
            "detectedSlides": [],
            "slides": [],
        }

    def resolve_slide_image(self, project: str, sub: str, filename: str) -> Path | None:
        if self.has_no_plan(project, sub):
            return None
        manifest = self._read_manifest(project, sub)
        if manifest:
            for slide in manifest.get("slides", []):
                if slide.get("file") == Path(filename).name:
                    source = Path(slide.get("sourcePath", ""))
                    if source.exists():
                        return source
        return self.find_image(project, sub, filename)

    def _invalidate_scan_cache(self, project: str | None = None, sub: str | None = None) -> None:
        if project and sub:
            key = (slug(project), slug(sub))
            self._scope_dirs_cache.pop(key, None)
            self._image_scan_cache.pop(key, None)
            self._teams_scope_dirs_cache.pop(key, None)
            self._teams_scope_ppt_files_cache.pop(key, None)
            self._source_ppt_cache.pop(key, None)
        else:
            self._scope_dirs_cache.clear()
            self._image_scan_cache.clear()
            self._teams_scope_dirs_cache.clear()
            self._teams_scope_ppt_files_cache.clear()
            self._source_ppt_cache.clear()
            self._source_ppt_files_cache = (0.0, [])

    def _archive_preview_cache(self, project: str, sub: str) -> None:
        directory = self._cache_dir(project, sub)
        if not directory.exists():
            return
        trash = self.settings.deleted_dir / "plan_preview_cache"
        trash.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        shutil.move(str(directory), str(trash / f"{directory.name}__{stamp}"))

    def clear_cache(self, project: str | None = None, sub: str | None = None) -> None:
        directory = self._cache_dir(project, sub) if project and sub else self.settings.preview_dir
        self._invalidate_scan_cache(project, sub)
        try:
            if directory.exists():
                self._archive_preview_cache(project, sub) if project and sub else None
                if not project or not sub:
                    trash = self.settings.deleted_dir / "plan_preview_cache"
                    trash.mkdir(parents=True, exist_ok=True)
                    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                    shutil.move(str(directory), str(trash / f"cache__{stamp}"))
        except OSError:
            pass
        except Exception:
            # A cache should never prevent the rest of the platform from loading.
            pass

    def clear_all_caches(self) -> None:
        self.clear_cache()
        self._master_candidates_cache = (0.0, [])
        try:
            if self.settings.section_ppt_dir.exists():
                trash = self.settings.deleted_dir / "plan_de_saisie_section_ppt"
                trash.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                shutil.move(str(self.settings.section_ppt_dir), str(trash / f"cache__{stamp}"))
        except OSError:
            pass

    # ---------- PowerPoint explicite ----------
    def _section_folder(self, project: str, sub: str, create: bool = False) -> Path:
        section = self.section_name(project, sub)
        directory = self.settings.section_ppt_dir / f"{safe_filename(section)}__{safe_filename(sub)}"
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        return directory

    def section_file(self, project: str, sub: str, create: bool = False) -> Path:
        directory = self._section_folder(project, sub, create=create)
        stem = safe_filename(self.section_name(project, sub))
        pptx = directory / f"{stem}.pptx"
        ppt = directory / f"{stem}.ppt"
        if pptx.exists() or not ppt.exists():
            return pptx
        return ppt

    def _copy_source_ppt_to_section(
        self,
        project: str,
        sub: str,
        source: Path | None = None,
        replace: bool = False,
    ) -> Path | None:
        if self.has_no_plan(project, sub):
            return None
        source = source or self.find_source_ppt(project, sub)
        if not source or not source.exists():
            return None
        directory = self._section_folder(project, sub, create=True)
        destination = directory / f"{safe_filename(self.section_name(project, sub))}{source.suffix.casefold()}"
        if destination.exists() and not replace:
            return destination
        if destination.exists() and replace:
            trash = self.settings.deleted_dir / "plan_de_saisie_section_ppt" / project / sub
            trash.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            shutil.move(str(destination), str(trash / f"{destination.stem}__{stamp}{destination.suffix}"))
        shutil.copy2(source, destination)
        return destination

    def _open_powerpoint_background(self):
        if not sys.platform.startswith("win"):
            raise RuntimeError("PowerPoint est disponible uniquement sur Windows pour la reconstruction des previews.")
        try:
            import win32com.client  # type: ignore
            import pythoncom  # type: ignore
            pythoncom.CoInitialize()
            try:
                app = win32com.client.DispatchEx("PowerPoint.Application")
            except Exception:
                app = win32com.client.Dispatch("PowerPoint.Application")
            return pythoncom, app
        except ImportError as exc:
            raise RuntimeError("pywin32 est requis pour reconstruire depuis PowerPoint : pip install pywin32") from exc

    def _export_existing_section_preview(
        self,
        project: str,
        sub: str,
        source_ppt: Path,
        slide_numbers: list[int] | None = None,
        detected_slides: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Réexporte le PPT déjà modifié, sans le reconstruire depuis le master.

        Cette méthode est appelée uniquement après une ouverture explicite du PPT.
        L'export se fait d'abord dans un dossier temporaire : si PowerPoint est fermé
        sans sauvegarde ou indisponible, l'ancien aperçu reste utilisable.
        """
        if self.has_no_plan(project, sub):
            raise RuntimeError(self.no_plan(project, sub)["message"])
        if not source_ppt.exists():
            raise FileNotFoundError("PPT Plan de saisie du sous-scope introuvable.")

        final_dir = self._cache_dir(project, sub)
        temp_dir = final_dir.parent / f".{final_dir.name}.refresh-{os.getpid()}-{time.time_ns()}"
        temp_dir.mkdir(parents=True, exist_ok=False)
        exported_names: list[str] = []
        pythoncom = app = presentation = None
        try:
            pythoncom, app = self._open_powerpoint_background()
            # ReadOnly évite qu'un simple export ne marque ou ne réécrive le PPT.
            presentation = app.Presentations.Open(str(source_ppt), ReadOnly=True, WithWindow=False)
            total = int(presentation.Slides.Count)
            if total <= 0:
                raise RuntimeError("Le PPT du sous-scope ne contient aucune slide.")
            selected_numbers = [int(number) for number in (slide_numbers or []) if 1 <= int(number) <= total]
            if not selected_numbers:
                selected_numbers = list(range(1, total + 1))
            for index, slide_no in enumerate(selected_numbers, 1):
                filename = f"slide_{index:02d}.png"
                image = temp_dir / filename
                presentation.Slides(slide_no).Export(
                    str(image),
                    "PNG",
                    self.settings.plan_preview_width,
                    self.settings.plan_preview_height,
                )
                if not image.exists():
                    raise RuntimeError(f"PowerPoint n'a pas exporté la slide {index}.")
                exported_names.append(filename)
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
        finally:
            try:
                if presentation is not None:
                    presentation.Close()
            except Exception:
                pass
            try:
                if app is not None:
                    app.Quit()
            except Exception:
                pass
            try:
                if pythoncom is not None:
                    pythoncom.CoUninitialize()
            except Exception:
                pass

        try:
            # L'ancien cache est conservé dans _deleted_backup avant remplacement.
            self._archive_preview_cache(project, sub)
            temp_dir.rename(final_dir)
            images = [final_dir / name for name in exported_names]
            data = self._write_manifest(
                project,
                sub,
                images,
                mode="powerpoint",
                ppt_name=source_ppt.name,
                slide_numbers=selected_numbers,
                detected_slides=detected_slides,
            )
            data["fromCache"] = False
            data["sourceMode"] = "powerpoint"
            data["sourcePptName"] = source_ppt.name
            data["sourceLocation"] = self._public_source_location(source_ppt)
            self._manifest_path(project, sub, create=True).write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            return self._public_manifest(data)
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    def refresh_after_edit(self, project: str, sub: str, known_mtime: int | None = None) -> dict[str, Any]:
        """Met à jour l'aperçu à partir du PPT du sous-scope sauvegardé."""
        if self.has_no_plan(project, sub):
            return self.no_plan(project, sub)
        source_ppt = self.section_file(project, sub)
        if not source_ppt.exists():
            raise FileNotFoundError(
                "Aucun PPT de sous-scope n'est enregistré. Cliquez d'abord sur « Ouvrir PPT » ou « Reconstruire depuis master »."
            )
        try:
            current_mtime = source_ppt.stat().st_mtime_ns
        except OSError:
            current_mtime = 0
        if known_mtime and current_mtime == known_mtime:
            data = self.slides(project, sub)
            data["unchanged"] = True
            data["message"] = (
                "Aucune nouvelle sauvegarde détectée dans le PPT. "
                "Enregistrez le fichier PowerPoint puis revenez dans la plateforme."
            )
            return data
        detected = self.matching_plan_slides(source_ppt)
        return self._export_existing_section_preview(
            project,
            sub,
            source_ppt,
            slide_numbers=[int(item["slideNo"]) for item in detected] or None,
            detected_slides=detected or None,
        )

    def import_detected_pages(self, project: str, sub: str) -> dict[str, Any]:
        """Exporte explicitement uniquement les pages correspondant au Plan de saisie."""
        if self.has_no_plan(project, sub):
            return self.no_plan(project, sub)

        local = self.section_file(project, sub)
        # Le chargement de la page vient de forcer la synchronisation Teams ;
        # réutiliser ce résultat évite un second parcours complet immédiat.
        candidate = self.find_source_ppt(project, sub, force=False)
        # Import strict : cette route n'accepte jamais le master ni une copie
        # locale comme remplacement silencieux de Teams.
        if not candidate:
            raise FileNotFoundError("Aucun PPT de sous-scope détecté dans Teams/OneDrive.")
        source = candidate
        detected = self.matching_plan_slides(source)
        if not detected:
            raise RuntimeError(
                "Aucune slide ne contient au moins deux rubriques Plan de saisie : "
                "Objectives, Accomplishments and progress this period, Key Risks & Issues, Goals for Next Period."
            )

        # La copie locale est le fichier qui sera ouvert/modifié ensuite. La
        # détection elle-même reste rapide et sans PowerPoint ; l'export des
        # images n'est lancé qu'après le clic explicite de l'utilisateur.
        destination = self._copy_source_ppt_to_section(project, sub, source, replace=local.exists())
        if not destination:
            raise FileNotFoundError("Impossible de préparer le PPT du sous-scope dans la plateforme.")
        data = self._export_existing_section_preview(
            project,
            sub,
            destination,
            slide_numbers=[int(item["slideNo"]) for item in detected],
            detected_slides=detected,
        )
        data["message"] = (
            f"{len(detected)} page(s) importée(s) : seules les slides contenant au moins "
            "deux rubriques Plan de saisie sont affichées."
        )
        try:
            source_mtime_ns = int(candidate.stat().st_mtime_ns)
        except OSError:
            source_mtime_ns = 0
        source_fields = {
            "sourceMode": "teams",
            "sourceOrigin": "teams",
            "sourcePptName": candidate.name,
            "sourcePptMtimeNs": source_mtime_ns,
            "sourceLocation": self._public_source_location(candidate),
            "message": data["message"],
        }
        data.update(source_fields)

        # _export_existing_section_preview() renvoie une version publique sans
        # chemins locaux. Mettre à jour le manifeste complet déjà écrit évite
        # d'effacer les sourcePath nécessaires au cache lors du prochain clic.
        manifest_path = self._manifest_path(project, sub, create=True)
        try:
            stored = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            stored = {}
        stored.update(source_fields)
        manifest_path.write_text(json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")
        return data

    @staticmethod
    def section_mtime(path: Path) -> int:
        try:
            return int(path.stat().st_mtime_ns)
        except OSError:
            return 0

    def _open_section_slide(self, source_ppt: Path, slide_no: int | None = None) -> None:
        """Ouvre le fichier et sélectionne la slide demandée lorsque PowerPoint le permet."""
        open_file(source_ppt)
        if not sys.platform.startswith("win") or not slide_no:
            return

        pythoncom = None
        try:
            import pythoncom  # type: ignore
            import win32com.client  # type: ignore
            pythoncom.CoInitialize()
            # Laisser Windows ouvrir le fichier associé, puis sélectionner la slide
            # dans la présentation effectivement ouverte. Cet appel est limité à
            # l'action explicite de l'utilisateur « Ouvrir PPT » / « Modifier ».
            time.sleep(1.0)
            powerpoint = win32com.client.GetActiveObject("PowerPoint.Application")
            powerpoint.Visible = True
            wanted = str(source_ppt.resolve()).casefold()
            for index in range(1, int(powerpoint.Presentations.Count) + 1):
                try:
                    presentation = powerpoint.Presentations(index)
                    opened = str(Path(str(presentation.FullName)).resolve()).casefold()
                    if opened == wanted and int(presentation.Slides.Count) >= int(slide_no):
                        presentation.Slides(int(slide_no)).Select()
                        break
                except Exception:
                    continue
        except Exception:
            # L'ouverture du PPT est déjà faite ; la sélection est seulement un confort.
            pass
        finally:
            try:
                if pythoncom is not None:
                    pythoncom.CoUninitialize()
            except Exception:
                pass

    def _create_section_ppt_from_images(self, project: str, sub: str) -> Path:
        """Crée une copie locale éditable quand seul un ancien export image est disponible."""
        if self.has_no_plan(project, sub):
            raise RuntimeError(self.no_plan(project, sub)["message"])
        images = self._all_images(project, sub, force=True)
        if not images:
            raise RuntimeError(
                self.master_info(project, sub)["message"]
                or "Aucune image Plan de saisie disponible pour créer le PPT du sous-scope."
            )
        try:
            from pptx import Presentation
            from pptx.util import Inches
        except ImportError as exc:
            raise RuntimeError("python-pptx est requis pour créer le PPT éditable du sous-scope.") from exc

        # Une copie créée depuis des images est toujours un .pptx.
        destination = self._section_folder(project, sub, create=True) / f"{safe_filename(self.section_name(project, sub))}.pptx"
        presentation = Presentation()
        presentation.slide_width = Inches(13.333)
        presentation.slide_height = Inches(7.5)
        for image in images:
            slide = presentation.slides.add_slide(presentation.slide_layouts[6])
            slide.shapes.add_picture(
                str(image),
                0,
                0,
                width=presentation.slide_width,
                height=presentation.slide_height,
            )
        presentation.save(destination)
        return destination

    def rebuild(self, project: str, sub: str) -> dict[str, Any]:
        if self.has_no_plan(project, sub):
            return self.no_plan(project, sub)
        master, master_matches = self._master_section_slides(project, sub)
        if not master:
            raise RuntimeError(self.master_info(project, sub)["message"])
        section, first, last = self.section_range(project, sub)
        if not first or not last:
            raise RuntimeError(f"Aucune plage Plan de saisie connue pour le sous-scope « {sub} ».")
        selected_master_numbers = [int(item["slideNo"]) for item in master_matches]
        if not selected_master_numbers:
            raise RuntimeError(
                f"Aucune page valide n'a été trouvée dans la section {section} du master global."
            )
        # Une reconstruction depuis le master produit toujours un .pptx,
        # même si une ancienne copie .ppt existe dans le dossier.
        destination = self._section_folder(project, sub, create=True) / f"{safe_filename(self.section_name(project, sub))}.pptx"
        if destination.exists():
            trash = self.settings.deleted_dir / "plan_de_saisie_section_ppt" / project / sub
            trash.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            shutil.move(str(destination), str(trash / f"{destination.stem}__{stamp}{destination.suffix}"))
        self.clear_cache(project, sub)
        preview_dir = self._cache_dir(project, sub, create=True)
        pythoncom = app = presentation = None
        try:
            pythoncom, app = self._open_powerpoint_background()
            shutil.copy2(master, destination)
            presentation = app.Presentations.Open(str(destination), WithWindow=False)
            total = int(presentation.Slides.Count)
            if first < 1 or last > total:
                raise RuntimeError(
                    f"Plage invalide pour {section}: {first}-{last}, total slides={total}. "
                    "Le fichier utilisé n'est pas le master global complet."
                )
            selected_set = set(selected_master_numbers)
            for slide_no in range(total, 0, -1):
                if slide_no not in selected_set:
                    presentation.Slides(slide_no).Delete()
            presentation.Save()
            slides = []
            for index in range(1, int(presentation.Slides.Count) + 1):
                image = preview_dir / f"slide_{index:02d}.png"
                presentation.Slides(index).Export(str(image), "PNG", self.settings.plan_preview_width, self.settings.plan_preview_height)
                slides.append(image)
            # Les numéros de slide sont désormais ceux du PPT local filtré
            # (1..N), ce qui permet au bouton Modifier de sélectionner la page
            # correcte après suppression des autres slides du master.
            local_detected = [
                {"slideNo": index, "headings": item.get("headings", [])}
                for index, item in enumerate(master_matches, 1)
            ]
            data = self._write_manifest(
                project,
                sub,
                slides,
                mode="powerpoint",
                ppt_name=destination.name,
                slide_numbers=list(range(1, len(slides) + 1)),
                detected_slides=local_detected,
            )
            data["fromCache"] = False
            # Cette branche est atteinte uniquement après le clic explicite
            # sur « Reconstruire depuis master ».
            data["sourceMode"] = "master"
            data["sourcePptName"] = master.name
            data["sourceLocation"] = self._public_source_location(master)
            self._manifest_path(project, sub, create=True).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            return self._public_manifest(data)
        finally:
            try:
                if presentation is not None:
                    presentation.Close()
            except Exception:
                pass
            try:
                if app is not None:
                    app.Quit()
            except Exception:
                pass
            try:
                if pythoncom is not None:
                    pythoncom.CoUninitialize()
            except Exception:
                pass

    def open_for_subscope(self, project: str, sub: str, slide_no: int | None = None) -> Path:
        if self.has_no_plan(project, sub):
            raise RuntimeError(self.no_plan(project, sub)["message"])
        destination = self.section_file(project, sub)
        if not destination.exists():
            source = self.find_source_ppt(project, sub, force=True)
            master, master_slides = self._master_section_slides(project, sub)
            if source:
                destination = self._copy_source_ppt_to_section(project, sub, source)
            elif master and master_slides:
                # Action explicite « Ouvrir PPT » : PowerPoint peut maintenant
                # reconstruire la section locale depuis le master fiable.
                self.rebuild(project, sub)
            # Avec un master complet, on découpe depuis la source officielle.
            # Sinon, une image historique permet tout de même de créer une copie
            # éditable locale ; l'interface reste disponible et le master pourra
            # être remplacé plus tard via « Remplacer master ».
            elif self.find_full_master():
                try:
                    self.rebuild(project, sub)
                except Exception:
                    if not self._all_images(project, sub, force=True):
                        raise
                    self._create_section_ppt_from_images(project, sub)
            else:
                self._create_section_ppt_from_images(project, sub)
        if not destination.exists():
            raise FileNotFoundError("PPT Plan de saisie du sous-scope introuvable.")
        self._open_section_slide(destination, slide_no)
        return destination

    def download_for_subscope(self, project: str, sub: str) -> Path:
        if self.has_no_plan(project, sub):
            raise RuntimeError(self.no_plan(project, sub)["message"])
        destination = self.section_file(project, sub)
        if not destination.exists():
            source = self.find_source_ppt(project, sub, force=True)
            master, master_slides = self._master_section_slides(project, sub)
            if source:
                destination = self._copy_source_ppt_to_section(project, sub, source)
            elif master and master_slides:
                # Le téléchargement est une action utilisateur explicite ; la
                # reconstruction du PPT local peut donc utiliser PowerPoint.
                self.rebuild(project, sub)
            # Un téléchargement ne doit pas déclencher PowerPoint. Si des
            # images existent, on peut préparer une copie locale sans COM ;
            # sinon l'utilisateur doit demander explicitement la reconstruction.
            elif self._all_images(project, sub, force=True):
                self._create_section_ppt_from_images(project, sub)
            else:
                raise RuntimeError(
                    "Le PPT du sous-scope n'est pas encore créé. Cliquez sur « Ouvrir PPT » "
                    "ou « Reconstruire depuis master » pour le générer."
                )
        return destination

    # ---------- Images/PPT éditables historiques ----------
    def resolve_plan_path(self, project: str, sub: str, filename: str) -> Path | None:
        return self.find_image(project, sub, filename)

    def plan_ppt_dirs(self, project: str, sub: str, create: bool = False) -> list[Path]:
        directories = [directory / "_editable_ppt" for directory in self._scope_dirs(project, sub)]
        if create:
            directories[0].mkdir(parents=True, exist_ok=True) if directories else None
        return directories

    def list_plan_ppts(self, project: str, sub: str) -> list[dict[str, Any]]:
        if self.has_no_plan(project, sub):
            return []
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for directory in self._scope_dirs(project, sub) + self.plan_ppt_dirs(project, sub):
            try:
                for path in directory.iterdir():
                    if path.is_file() and path.suffix.casefold() in PPT_EXTENSIONS and not path.name.startswith("~$"):
                        key = str(path.resolve()).casefold()
                        if key not in seen:
                            seen.add(key)
                            result.append({**file_metadata(path), "folder": directory.name})
            except OSError:
                continue
        source = self.find_source_ppt(project, sub)
        if source:
            try:
                key = str(source.resolve()).casefold()
                if key not in seen:
                    result.append({**file_metadata(source), "folder": source.parent.name, "source": "Teams/OneDrive"})
            except OSError:
                pass
        result.sort(key=lambda item: item["modified"], reverse=True)
        return result

    def resolve_plan_ppt(self, project: str, sub: str, filename: str) -> Path | None:
        if self.has_no_plan(project, sub):
            return None
        wanted = Path(filename).name
        for directory in self._scope_dirs(project, sub) + self.plan_ppt_dirs(project, sub):
            path = safe_join(directory, wanted)
            if path and path.exists() and path.is_file() and path.suffix.casefold() in PPT_EXTENSIONS:
                return path
        source = self.find_source_ppt(project, sub)
        if source and source.name == wanted:
            return source
        return None

    def create_or_get_editable_ppt(self, project: str, sub: str, image_name: str = "") -> Path:
        if self.has_no_plan(project, sub):
            raise RuntimeError(self.no_plan(project, sub)["message"])
        existing = self.resolve_plan_ppt(project, sub, image_name) if image_name else None
        if existing:
            return existing
        image = self.find_image(project, sub, image_name or None)
        if not image:
            raise FileNotFoundError("Image Plan de saisie introuvable.")
        directory = self.plan_ppt_dirs(project, sub, create=True)[0]
        destination = directory / f"{safe_filename(image.stem)}_editable.pptx"
        if destination.exists():
            return destination
        try:
            from pptx import Presentation
            from pptx.util import Inches, Pt
        except ImportError as exc:
            raise RuntimeError("python-pptx est requis : pip install python-pptx") from exc
        presentation = Presentation()
        presentation.slide_width = Inches(13.333)
        presentation.slide_height = Inches(7.5)
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_picture(str(image), 0, 0, width=presentation.slide_width, height=presentation.slide_height)
        label = slide.shapes.add_textbox(Inches(0.25), Inches(0.15), Inches(4.5), Inches(0.45))
        label.text_frame.text = "Plan de saisie éditable"
        label.text_frame.paragraphs[0].font.size = Pt(14)
        presentation.save(destination)
        return destination
