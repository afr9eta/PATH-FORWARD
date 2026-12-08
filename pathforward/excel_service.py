from __future__ import annotations

"""Lecture Excel, rattachement Projet -> Sous-scope et surveillance OneDrive."""

import hashlib
import json
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .config import (
    ALL_PROJECT_LABEL,
    ALL_SHEET_SLUGS,
    PROJECT_DISPLAY_ORDER,
    PROJECT_NAME_ALIASES,
    ROOT_PROJECTS,
    SUBSCOPE_PROJECT_OVERRIDE,
    VALUE_COLS,
)
from .utils import clean, slug, to_number


PROJECT_COL = "Name Of Project"
HIDDEN_SHEETS = {"ARCHIVE", "INDEX", "SOMMAIRE"}


def normalize_headers(headers: list[Any], max_cols: int) -> list[str]:
    result: list[str] = []
    seen: dict[str, int] = {}
    for index in range(max_cols):
        name = clean(headers[index]) if index < len(headers) else ""
        name = name or f"Colonne {index + 1}"
        seen[name] = seen.get(name, 0) + 1
        result.append(name if seen[name] == 1 else f"{name} ({seen[name]})")
    return result


def read_sheet(worksheet) -> tuple[list[str], list[list[str]]]:
    rows = [[clean(cell) for cell in row] for row in worksheet.iter_rows(values_only=True)]
    while rows and not any(rows[-1]):
        rows.pop()
    headers = rows[0] if rows else []
    values = rows[1:] if len(rows) > 1 else []
    max_cols = max([len(headers), *(len(row) for row in values)] or [0])
    headers = normalize_headers(headers, max_cols)
    values = [row + [""] * (max_cols - len(row)) for row in values if any(row)]
    return headers, values


def canonical_project_label(value: Any) -> str:
    raw = clean(value)
    if not raw:
        return ""
    normalized = slug(raw)
    if normalized in PROJECT_NAME_ALIASES:
        return PROJECT_NAME_ALIASES[normalized]
    if "go_to_market" in normalized or "market_strategy" in normalized or "gotomarket" in normalized:
        return ROOT_PROJECTS[0]
    if "win" in normalized and "france" in normalized:
        return ROOT_PROJECTS[1]
    if ("owning" in normalized and ("manufacturing" in normalized or "operations" in normalized)) \
            or "margin_optimization" in normalized or "manufactur" in normalized:
        return ROOT_PROJECTS[2]
    if normalized in ALL_SHEET_SLUGS:
        return ALL_PROJECT_LABEL
    return raw


def project_values_from_column(headers: list[str], rows: list[list[str]]) -> list[str]:
    if PROJECT_COL not in headers:
        return []
    index = headers.index(PROJECT_COL)
    return [canonical_project_label(row[index]) for row in rows if index < len(row) and clean(row[index])]


def dominant_project_from_values(values: list[str]) -> str:
    values = [value for value in values if value]
    if not values:
        return ""
    roots_present = {value for value in values if value in ROOT_PROJECTS}
    if len(roots_present) >= 2:
        return ALL_PROJECT_LABEL
    return Counter(values).most_common(1)[0][0]


def is_all_sheet(sheet_name: str, headers: list[str], rows: list[list[str]]) -> bool:
    sheet_slug = slug(sheet_name)
    if sheet_slug in ALL_SHEET_SLUGS or sheet_slug.startswith("all_") or sheet_slug.endswith("_all"):
        return True
    values = project_values_from_column(headers, rows)
    return bool(values and dominant_project_from_values(values) == ALL_PROJECT_LABEL)


def resolve_sheet_project(sheet_name: str, headers: list[str], rows: list[list[str]]) -> str:
    """Applique les règles fixes, puis la valeur dominante de Name Of Project."""
    if is_all_sheet(sheet_name, headers, rows):
        return ALL_PROJECT_LABEL
    sheet_slug = slug(sheet_name)
    override = SUBSCOPE_PROJECT_OVERRIDE.get(sheet_slug)
    if override:
        return override

    # Accepte aussi les variantes de feuilles comme ``MOROCCO 2026`` ou
    # ``KPI - Tangier`` sans créer un projet artificiel dans la navigation.
    for alias, project_label in sorted(
        SUBSCOPE_PROJECT_OVERRIDE.items(), key=lambda item: len(item[0]), reverse=True
    ):
        if sheet_slug.startswith(alias + "_") or sheet_slug.endswith("_" + alias) \
                or f"_{alias}_" in f"_{sheet_slug}_":
            return project_label

    project = dominant_project_from_values(project_values_from_column(headers, rows))
    return project


def sort_projects(projects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def key(item: dict[str, Any]):
        label = item.get("label", "")
        return (PROJECT_DISPLAY_ORDER.index(label) if label in PROJECT_DISPLAY_ORDER else len(ROOT_PROJECTS), label.casefold())
    return sorted(projects, key=key)


def sheet_kpis(headers: list[str], rows: list[list[str]]) -> dict[str, Any]:
    positions = {header: index for index, header in enumerate(headers)}

    def unique_values(column: str) -> list[str]:
        index = positions.get(column)
        if index is None:
            return []
        return sorted({row[index] for row in rows if index < len(row) and row[index]})

    total_cells = sum(1 for row in rows for value in row if clean(value))
    fill_rate = round(100 * total_cells / (len(rows) * len(headers))) if rows and headers else 0
    totals: dict[str, float] = {}
    for column in VALUE_COLS:
        index = positions.get(column)
        if index is None:
            continue
        numbers = [to_number(row[index]) for row in rows if index < len(row)]
        numbers = [number for number in numbers if number is not None]
        if numbers:
            totals[column] = round(sum(numbers), 2)
    return {
        "kpiCount": len(rows),
        "responsables": unique_values("Responsable"),
        "dates": unique_values("Date_maj"),
        "fillRate": fill_rate,
        "totals": totals,
    }


def projects_revision(projects: list[dict[str, Any]]) -> str:
    """Empreinte du contenu affiché, indépendante de la date OneDrive du fichier."""
    payload = json.dumps(projects, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


class ExcelService:
    def __init__(self, settings):
        self.settings = settings
        self.excel_file = settings.excel_file
        self._lock = threading.RLock()
        self._cache: dict[str, Any] | None = None
        self._cache_signature: tuple[int, int] | None = None
        self._event_version = 0
        self._watcher_started = False
        self._stop_event = threading.Event()

    @property
    def event_version(self) -> int:
        return self._event_version

    def signature(self) -> tuple[int, int] | None:
        try:
            stat = self.excel_file.stat()
            return stat.st_mtime_ns, stat.st_size
        except OSError:
            return None

    def _wait_ready(self, timeout: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout
        previous = None
        stable = 0
        while time.monotonic() < deadline:
            current = self.signature()
            if current and current == previous:
                stable += 1
                if stable >= max(1, self.settings.excel_stable_checks):
                    return True
            else:
                stable = 0
                previous = current
            time.sleep(self.settings.excel_ready_interval)
        return False

    def _load_uncached(self) -> dict[str, Any]:
        if not self.excel_file.exists():
            return {
                "ok": False,
                "error": f"Fichier Excel officiel introuvable : {self.excel_file.name}",
                "excel": self.excel_file.name,
                "excelName": self.excel_file.name,
                "excelSourceMode": self.settings.excel_source_mode,
                "projects": [],
            }
        try:
            import openpyxl
        except ImportError as exc:
            raise RuntimeError("openpyxl est requis : pip install openpyxl") from exc

        workbook = openpyxl.load_workbook(
            self.excel_file, read_only=True, data_only=True,
            keep_vba=self.excel_file.suffix.casefold() == ".xlsm",
        )
        try:
            projects: dict[str, dict[str, Any]] = {}
            for worksheet in workbook.worksheets:
                sheet_name = worksheet.title.strip()
                if sheet_name.upper() in HIDDEN_SHEETS:
                    continue
                headers, rows = read_sheet(worksheet)
                if not headers:
                    continue
                label = resolve_sheet_project(sheet_name, headers, rows)
                # Une feuille sans rattachement fiable n'est pas exposée sous un
                # faux projet. Elle reste intacte dans Excel et pourra être
                # rattachée explicitement dans SUBSCOPE_PROJECT_OVERRIDE.
                if not label:
                    continue
                projects.setdefault(label, {"label": label, "subs": []})["subs"].append({
                    "name": sheet_name,
                    "headers": headers,
                    "rows": rows,
                    "rowCount": len(rows),
                    "kpi": sheet_kpis(headers, rows),
                })
            ordered_projects = sort_projects(list(projects.values()))
            updated = datetime.fromtimestamp(self.excel_file.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            return {
                "ok": True,
                "excel": self.excel_file.name,
                "excelName": self.excel_file.name,
                "excelSourceMode": self.settings.excel_source_mode,
                "updated": updated,
                "contentRevision": projects_revision(ordered_projects),
                "projects": ordered_projects,
            }
        finally:
            try:
                workbook.close()
            except Exception:
                pass

    def load(self, force: bool = False) -> dict[str, Any]:
        current_signature = self.signature()
        with self._lock:
            if self._cache is not None and not force and current_signature == self._cache_signature:
                data = dict(self._cache)
                data.update(fromCache=True, eventVersion=self._event_version)
                return data
            try:
                data = self._load_uncached()
            except Exception as exc:
                if self._cache is not None:
                    data = dict(self._cache)
                    data.update(
                        fromCache=True,
                        syncing=True,
                        warning="Fichier Excel en cours de synchronisation ou verrouillé. Ancienne version affichée.",
                        errorDetail=str(exc),
                    )
                else:
                    data = {
                        "ok": False,
                        "error": str(exc),
                        "excel": self.excel_file.name,
                        "excelName": self.excel_file.name,
                        "projects": [],
                    }
            data["eventVersion"] = self._event_version
            data["fromCache"] = False if data.get("ok") and not data.get("syncing") else True
            if data.get("ok") and not data.get("syncing"):
                self._cache = data
                self._cache_signature = current_signature
            return data

    def _watch_loop(self, callback: Callable[[], None] | None) -> None:
        previous = self.signature()
        while not self._stop_event.wait(self.settings.excel_poll_seconds):
            current = self.signature()
            if current == previous:
                continue
            if not self._wait_ready():
                continue
            previous = self.signature()
            # OneDrive peut modifier uniquement le timestamp, ou synchroniser le
            # fichier en plusieurs étapes. Ne prévenir les navigateurs que si les
            # données réellement affichées ont changé.
            before = self._cache.get("contentRevision") if self._cache else None
            data = self.load(force=True)
            after = data.get("contentRevision") if data.get("ok") and not data.get("syncing") else None
            if not after or after == before:
                continue
            self._event_version += 1
            if callback:
                try:
                    callback()
                except Exception:
                    pass

    def start_watcher(self, callback: Callable[[], None] | None = None) -> None:
        if self._watcher_started:
            return
        self._watcher_started = True
        threading.Thread(target=self._watch_loop, args=(callback,), daemon=True, name="pathforward-excel-watcher").start()

    def stop_watcher(self) -> None:
        self._stop_event.set()
