from __future__ import annotations

"""Configuration portable et découverte rapide des ressources Path Forward."""

import json
import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_FILE = Path(os.environ.get("PF_CONFIG", str(BASE_DIR / "config.json"))).expanduser()

ROOT_PROJECTS = [
    "Go to market strategy",
    "Win in France",
    "Owning manufacturing & Operations - Margin optimization",
]
ALL_PROJECT_LABEL = "All"
PROJECT_DISPLAY_ORDER = ROOT_PROJECTS + [ALL_PROJECT_LABEL]
ALL_SHEET_SLUGS = {
    "all", "tout", "tous", "consolidation", "consolidated", "global", "overview"
}

# Ces sous-scopes existent dans le fichier Excel, mais ils sont rattachés à
# Morocco et ne possèdent volontairement aucun Plan de saisie dédié. Cette
# règle métier doit être appliquée avant toute recherche Teams, cache ou master.
NO_PLAN_SUBSCOPE_SLUGS = {"roe", "wca"}

SUBSCOPE_PROJECT_OVERRIDE = {
    "morocco": ROOT_PROJECTS[0],
    "maroc": ROOT_PROJECTS[0],
    "spain": ROOT_PROJECTS[0],
    "espagne": ROOT_PROJECTS[0],
    "benelux": ROOT_PROJECTS[0],
    "russia": ROOT_PROJECTS[0],
    "germany": ROOT_PROJECTS[0],
    "allemagne": ROOT_PROJECTS[0],
    "roe": ROOT_PROJECTS[0],
    "wca": ROOT_PROJECTS[0],
    "france": ROOT_PROJECTS[1],
    "france_sanijura": ROOT_PROJECTS[1],
    "france_jacob_delafon": ROOT_PROJECTS[1],
    "france_jd": ROOT_PROJECTS[1],
    "hr": ROOT_PROJECTS[1],
    "tangier": ROOT_PROJECTS[2],
    "tanger": ROOT_PROJECTS[2],
    "pricing_optimization": ROOT_PROJECTS[2],
    "pricing": ROOT_PROJECTS[2],
    "strategic_sourcing": ROOT_PROJECTS[2],
    "strategic": ROOT_PROJECTS[2],
    "indirect_sourcing": ROOT_PROJECTS[2],
    "indirect": ROOT_PROJECTS[2],
    "supply_chain_cost_to_serve": ROOT_PROJECTS[2],
    "supply_chain_and_cost_to_serve": ROOT_PROJECTS[2],
    "supply_chain": ROOT_PROJECTS[2],
    "troyes": ROOT_PROJECTS[2],
    "champagnole": ROOT_PROJECTS[2],
}

PROJECT_NAME_ALIASES = {
    "go_to_market": ROOT_PROJECTS[0],
    "go_to_market_strategy": ROOT_PROJECTS[0],
    "gotomarket": ROOT_PROJECTS[0],
    "g2m": ROOT_PROJECTS[0],
    "market_strategy": ROOT_PROJECTS[0],
    "win_in_france": ROOT_PROJECTS[1],
    "win_france": ROOT_PROJECTS[1],
    "france": ROOT_PROJECTS[1],
    "wif": ROOT_PROJECTS[1],
    "owning_manufacturing_operations_margin_optimization": ROOT_PROJECTS[2],
    "owning_manufacturing_operations": ROOT_PROJECTS[2],
    "owning_manufacturing": ROOT_PROJECTS[2],
    "manufacturing_operations": ROOT_PROJECTS[2],
    "margin_optimization": ROOT_PROJECTS[2],
    "operations_margin_optimization": ROOT_PROJECTS[2],
    "all": ALL_PROJECT_LABEL,
    "consolidation": ALL_PROJECT_LABEL,
    "consolidated": ALL_PROJECT_LABEL,
    "global": ALL_PROJECT_LABEL,
}

PLAN_SECTION_ALIASES = {
    "morocco": "MOROCCO",
    "maroc": "MOROCCO",
    "spain": "SPAIN",
    "espagne": "SPAIN",
    "benelux": "BENELUX",
    "russia": "RUSSIA",
    "germany": "GERMANY",
    "allemagne": "GERMANY",
    "roe": "ROE",
    "wca": "WCA",
    "france": "WIN IN FRANCE",
    "france_jacob_delafon": "WIN IN FRANCE",
    "france_jd": "WIN IN FRANCE",
    "france_sanijura": "FRANCE-SANIJURA",
    "win_in_france": "WIN IN FRANCE",
    "champagnole": "CHAMPAGNOLE",
    "pricing": "Pricing Optimization",
    "pricing_optimization": "Pricing Optimization",
    "strategic": "Strategic Sourcing",
    "strategic_sourcing": "Strategic Sourcing",
    "indirect": "Strategic Sourcing",
    "indirect_sourcing": "Strategic Sourcing",
    "tangier": "Tangier",
    "tanger": "Tangier",
    "supply_chain": "Supply chain & Cost to serve",
    "supply_chain_and_cost_to_serve": "Supply chain & Cost to serve",
    "supply_chain_cost_to_serve": "Supply chain & Cost to serve",
    "troyes": "Troyes",
    "all": "ALL",
    "consolidation": "ALL",
    "consolidated": "ALL",
    "global": "ALL",
    "overview": "ALL",
}

PLAN_FIXED_RANGES = {
    "MOROCCO": (1, 4),
    "SPAIN": (5, 6),
    "BENELUX": (7, 7),
    "RUSSIA": (8, 8),
    "GERMANY": (9, 11),
    "WIN IN FRANCE": (12, 22),
    "FRANCE-SANIJURA": (23, 24),
    "CHAMPAGNOLE": (25, 26),
    "Pricing Optimization": (27, 27),
    "Strategic Sourcing": (28, 29),
    "Tangier": (30, 34),
    "Supply chain & Cost to serve": (35, 36),
    "Troyes": (37, 37),
}

VALUE_COLS = [
    "2025 May (Act)", "2026 May (Act)", "2026 May (Plan)",
    "2025 May YTD (Act)", "2026 May YTD (Act)", "2026 May YTD (Plan)",
    "2026 Forecast", "2026 Plan", "2027 Plan", "2028 Plan", "2029 Plan", "2030 Plan",
]

SKIP_DIRS = {
    ".git", ".venv", "venv", "node_modules", "appdata", "__pycache__",
    "_deleted_backup", "$recycle.bin", "system volume information",
}


def _load_json() -> dict[str, Any]:
    if not CONFIG_FILE.exists():
        return {}
    try:
        value = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except Exception as exc:
        print(f"[CONFIG] Impossible de lire {CONFIG_FILE.name}: {exc}")
        return {}


def expand_path(value: Any) -> Path | None:
    text = str(value or "").strip()
    return Path(os.path.expandvars(text)).expanduser() if text else None


def portable_path(value: Any) -> Path | None:
    """Résout aussi les chemins relatifs depuis le dossier de l'application."""
    path = expand_path(value)
    if path is None or path.is_absolute():
        return path
    return BASE_DIR / path


def slug(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", "_", text.casefold()).strip("_")


def _dedupe(paths: Iterable[Path]) -> list[Path]:
    result: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        try:
            p = Path(path)
            key = str(p.resolve()).casefold()
        except Exception:
            continue
        if key not in seen:
            seen.add(key)
            result.append(p)
    return result


def environment_roots() -> list[Path]:
    """Racines légères : ne parcourt jamais tout le profil utilisateur sans filtre."""
    profiles = [Path.home()]
    user_profile = os.environ.get("USERPROFILE")
    if user_profile:
        profiles.append(Path(user_profile).expanduser())
    roots: list[Path] = []
    # USERPROFILE est généralement tout le profil Windows : ne pas le parcourir
    # récursivement, les dossiers OneDrive/Kohler sont ajoutés par leurs noms ci-dessous.
    for env_name in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        value = os.environ.get(env_name)
        if value:
            roots.append(Path(value).expanduser())
    parents: list[Path] = []
    for profile in _dedupe(profiles):
        parents.extend([profile, profile / "Downloads", profile / "Documents"])
    for parent in _dedupe(parents):
        try:
            if not parent.exists():
                continue
            for child in parent.iterdir():
                if not child.is_dir():
                    continue
                name = child.name.casefold()
                if any(token in name for token in ("onedrive", "kohler", "sharepoint", "path forward", "plateforme")):
                    roots.append(child)
        except OSError:
            continue
    return [p for p in _dedupe(roots) if p.exists() and p.is_dir()]


def _walk_files(roots: Iterable[Path], suffixes: set[str], name_predicate, max_depth: int = 8) -> list[Path]:
    found: list[Path] = []
    for root in _dedupe(roots):
        if not root.exists() or not root.is_dir():
            continue
        try:
            root_depth = len(root.parts)
            for current, dirs, files in os.walk(root):
                dirs[:] = [d for d in dirs if d.casefold() not in SKIP_DIRS and not d.startswith("~$")]
                if len(Path(current).parts) - root_depth > max_depth:
                    dirs[:] = []
                    continue
                for filename in files:
                    if Path(filename).suffix.casefold() not in suffixes:
                        continue
                    path = Path(current) / filename
                    if name_predicate(path):
                        found.append(path)
        except OSError:
            continue
    return _dedupe(found)


def _preferred_excel_names(config: dict[str, Any]) -> list[str]:
    raw = os.environ.get("PF_EXCEL_KEYWORDS")
    values = [v.strip() for v in raw.split(";") if v.strip()] if raw else config.get("preferred_excel_name_keywords")
    if not values:
        values = ["ThePathForward - Copie (2)", "Copie (2)"]
    return [re.sub(r"[^a-z0-9]+", "", str(v).casefold()) for v in values]


def discover_excel(config: dict[str, Any]) -> tuple[Path, str]:
    explicit = expand_path(os.environ.get("PF_EXCEL") or config.get("excel_file"))
    if explicit and explicit.exists():
        return explicit, "config/env"

    roots = environment_roots()
    preferred = _preferred_excel_names(config)

    def candidate(path: Path) -> bool:
        if path.name.startswith("~$") or "_deleted_backup" in str(path).casefold():
            return False
        if "backup" in str(path).casefold():
            return False
        parts = {p.casefold() for p in path.parts}
        return "automatisation" in parts or "automation" in parts or "pathforward" in path.stem.casefold().replace(" ", "")

    files = _walk_files(roots, {".xlsx", ".xlsm", ".xls"}, candidate, max_depth=8)
    if not files:
        fallback = BASE_DIR / "data" / "ThePathForward.xlsm"
        return fallback, "fallback"

    def score(path: Path) -> tuple[int, float]:
        compact = re.sub(r"[^a-z0-9]+", "", path.name.casefold())
        text = str(path).casefold()
        value = 0
        if "automatisation" in text or "automation" in text:
            value += 100
        if "pathforward" in compact:
            value += 100
        if any(k and k in compact for k in preferred):
            value += 500
        if path.suffix.casefold() == ".xlsm":
            value += 10
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0
        return value, mtime

    files.sort(key=score, reverse=True)
    return files[0], "auto"


def _discover_platform(config: dict[str, Any]) -> Path:
    explicit = expand_path(os.environ.get("PF_PLAT") or config.get("platform_dir"))
    if explicit:
        return explicit

    default = BASE_DIR / "platform_data"
    candidates = [default, BASE_DIR, BASE_DIR.parent]
    for root in environment_roots():
        candidates.extend([root, root / "platform_data"])
        try:
            for child in root.iterdir():
                if child.is_dir() and "plateforme" in child.name.casefold():
                    candidates.extend([child, child / "platform_data"])
        except OSError:
            continue

    def score(path: Path) -> int:
        if not path.exists() or not path.is_dir():
            return -1
        points = 0
        if (path / "plan_de_saisie_ppt" / "Plan De Saisie.pptx").exists():
            points += 1000
        for name, value in (("plan de saisie", 30), ("plan_de_saisie_preview", 20), ("backup", 20), ("pathforward_ppt", 20)):
            if (path / name).exists():
                points += value
        return points

    ranked = sorted(((score(p), p) for p in _dedupe(candidates)), key=lambda x: x[0], reverse=True)
    return ranked[0][1] if ranked and ranked[0][0] > 0 else default


def _legacy_roots(platform: Path) -> list[Path]:
    roots = [platform, BASE_DIR, BASE_DIR.parent, Path.home() / "Downloads" / "plateforme"]
    for root in environment_roots():
        roots.extend([root, root / "platform_data"])
    return [p for p in _dedupe(roots) if p.exists() and p.is_dir()]


def _team_folder_name(name: str) -> bool:
    """Identifie un dossier Teams Path Forward sans dépendre d'un utilisateur Windows."""
    value = slug(name)
    is_path_forward = "path" in value and "forward" in value
    is_win_as_one = "win" in value and "one" in value
    return "general" in value and (is_path_forward or is_win_as_one)


def _team_container_name(name: str) -> bool:
    value = slug(name)
    return ("path" in value and "forward" in value) or ("win" in value and "one" in value)


def discover_team_general_roots(
    excel_file: Path | None,
    extra_roots: Iterable[Path] = (),
) -> list[Path]:
    """Trouve le canal Teams « General » voisin du dossier Automatisation.

    Exemple détecté automatiquement :
    Kohler Co / Path forward - WIN AS ONE - General
    Aucun nom de profil Windows ni chemin personnel n'est intégré au code.
    """
    candidates: list[Path] = []
    anchors: list[Path] = []
    # Le dossier Excel peut être dans Automatisation, tandis que General est
    # un dossier frère à plusieurs niveaux. Remonter davantage reste léger :
    # on ne parcourt que les enfants directs de ces ancres.
    try:
        if excel_file:
            start = Path(excel_file).parent
            anchors.extend([start, *list(start.parents)[:6]])
    except (OSError, TypeError):
        pass

    # La racine Teams peut être synchronisée dans « Kohler Co » alors que le
    # classeur officiel vient d'une autre bibliothèque OneDrive. La chercher
    # aussi depuis les racines d'environnement rend la détection indépendante
    # du nom Windows et du chemin choisi pour Excel.
    roots = list(environment_roots()) + [Path(path) for path in extra_roots]
    configured = os.environ.get("PF_TEAMS_GENERAL", "").strip()
    if configured:
        separator = ";" if ";" in configured else os.pathsep
        roots.extend(
            path for path in (expand_path(value) for value in configured.split(separator))
            if path is not None
        )
    for root in roots:
        try:
            anchors.append(root)
            anchors.extend(list(root.parents)[:1])
        except (OSError, TypeError):
            continue

    generic_containers = {
        "documents", "shared_documents", "documents_partages", "teams",
        "sharepoint", "sites", "shared_libraries", "bibliotheques_partagees",
    }

    def inspect(directory: Path, allow_generic_child: bool = True) -> None:
        try:
            if not directory.exists() or not directory.is_dir():
                return
            if _team_folder_name(directory.name):
                candidates.append(directory)
            children = [child for child in directory.iterdir() if child.is_dir()]
            if _team_container_name(directory.name):
                candidates.extend(child for child in children if slug(child.name) == "general")
            for child in children:
                if _team_folder_name(child.name):
                    candidates.append(child)
                    continue
                if _team_container_name(child.name):
                    try:
                        candidates.extend(
                            grandchild for grandchild in child.iterdir()
                            if grandchild.is_dir() and slug(grandchild.name) == "general"
                        )
                    except OSError:
                        pass
                    continue
                child_slug = slug(child.name)
                if allow_generic_child and (
                    child_slug in generic_containers
                    or "kohler" in child_slug
                    or "onedrive" in child_slug
                ):
                    inspect(child, allow_generic_child=False)
        except OSError:
            return

    for anchor in _dedupe(anchors):
        try:
            inspect(anchor)
        except OSError:
            continue
    return [path for path in _dedupe(candidates) if path.exists() and path.is_dir()]


@dataclass(slots=True)
class Settings:
    base_dir: Path
    config_file: Path
    raw: dict[str, Any]
    excel_file: Path
    excel_source_mode: str
    platform_dir: Path
    data_roots: list[Path]
    plan_roots: list[Path]
    backup_roots: list[Path]
    root_general_dirs: list[Path] = field(default_factory=list)
    team_general_roots: list[Path] = field(default_factory=list)
    extra_source_backup_dirs: dict[tuple[str, str], list[Path]] = field(default_factory=dict)
    pathforward_ppts: dict[tuple[str, str], Path] = field(default_factory=dict)
    plan_image_first: bool = True
    excel_poll_seconds: float = 1.0
    excel_ready_interval: float = 0.35
    excel_stable_checks: int = 2
    plan_preview_width: int = 1200
    plan_preview_height: int = 675
    path_forward_slide_no: int = 2
    backup_scan_cache_ttl: float = 3.0
    host: str = "127.0.0.1"
    port: int = 8050
    tls_cert: Path | None = None
    tls_key: Path | None = None
    allow_insecure_network: bool = False

    @property
    def static_dir(self) -> Path:
        return self.base_dir / "static"

    @property
    def deleted_dir(self) -> Path:
        return self.platform_dir / "_deleted_backup"

    @property
    def plan_dir(self) -> Path:
        return self.platform_dir / "plan de saisie"

    @property
    def preview_dir(self) -> Path:
        return self.platform_dir / "plan_de_saisie_preview"

    @property
    def section_ppt_dir(self) -> Path:
        return self.platform_dir / "plan_de_saisie_ppt_sections"

    @property
    def platform_master(self) -> Path:
        return self.platform_dir / "plan_de_saisie_ppt" / "Plan De Saisie.pptx"

    @property
    def bundled_master(self) -> Path:
        return self.base_dir / "bundled_assets" / "plan_de_saisie" / "Plan De Saisie.pptx"

    @property
    def configured_master(self) -> Path | None:
        return expand_path(os.environ.get("PF_PLAN_MASTER_PPT") or self.raw.get("plan_master_ppt"))

    def ensure_dirs(self) -> None:
        for directory in (self.platform_dir, self.plan_dir, self.preview_dir, self.section_ppt_dir,
                          self.platform_master.parent, self.platform_dir / "backup",
                          self.platform_dir / "pathforward_ppt", self.platform_dir / "auth",
                          self.platform_dir / "ai", self.platform_dir / "ai" / "knowledge_docs",
                          self.deleted_dir):
            directory.mkdir(parents=True, exist_ok=True)

    def startup_log(self, master_name: str, master_count: int | None) -> None:
        print(f"[Path Forward] Dossier plateforme : {self.platform_dir}")
        print(f"[Path Forward] Excel utilisé : {self.excel_file} ({self.excel_source_mode})")
        print(f"[Path Forward] Racine PPT liée à Excel : {self.excel_file.parent}")
        print(f"[Path Forward] Polling Excel : {self.excel_poll_seconds:g}s")
        print("[Path Forward] Dossiers Teams General détectés :")
        for path in self.team_general_roots:
            print(f"  - {path}")
        if not self.team_general_roots:
            print("  - Aucun dossier Teams General trouvé automatiquement")
        print("[Path Forward] Dossiers plans détectés :")
        detected_plans = [path for path in self.plan_roots if path.exists()]
        for path in detected_plans:
            print(f"  - {path}")
        if not detected_plans:
            print("  - Aucun dossier de plan trouvé")
        print("[Path Forward] Dossiers backups détectés :")
        detected_backups = [path for path in self.backup_roots if path.exists()]
        printed: set[str] = set()
        for path in detected_backups:
            printed.add(str(path.resolve()).casefold())
            print(f"  - {path}")
        # Certains canaux Teams rangent le fichier directement dans
        # General / Projet / Sous-scope, sans dossier nommé backup. Afficher
        # aussi la racine source permet de vérifier immédiatement la détection.
        for path in self.team_general_roots:
            try:
                key = str(path.resolve()).casefold()
            except OSError:
                key = str(path).casefold()
            if path.exists() and key not in printed:
                print(f"  - Source Teams/OneDrive : {path}")
        if not detected_backups:
            if not any(path.exists() for path in self.team_general_roots):
                print("  - Aucun dossier de backup trouvé")
        if master_name:
            print(f"[Path Forward] Master PPT utilisé : {master_name} (slides={master_count or 'inconnu'})")
        else:
            print("[Path Forward] Master PPT utilisé : aucun master global complet détecté")


def _keyed_paths(raw: Any, list_values: bool = False) -> dict[tuple[str, str], Any]:
    result: dict[tuple[str, str], Any] = {}
    if not isinstance(raw, dict):
        return result
    for key, value in raw.items():
        parts = str(key).split("|", 1)
        if len(parts) != 2:
            continue
        if list_values:
            values = value if isinstance(value, list) else [value]
            result[(slug(parts[0]), slug(parts[1]))] = [p for p in (expand_path(v) for v in values) if p]
        else:
            path = expand_path(value)
            if path:
                result[(slug(parts[0]), slug(parts[1]))] = path
    return result


def load_settings() -> Settings:
    raw = _load_json()
    excel_file, excel_mode = discover_excel(raw)
    platform = _discover_platform(raw)
    raw_source_roots = os.environ.get("PF_ROOTS")
    if raw_source_roots:
        separator = ";" if ";" in raw_source_roots else os.pathsep
        configured_roots = [p for p in (expand_path(v) for v in raw_source_roots.split(separator)) if p]
    else:
        configured_roots = [p for p in (expand_path(v) for v in (raw.get("source_roots") or [])) if p]
    raw_team_roots = os.environ.get("PF_TEAMS_GENERAL")
    if raw_team_roots:
        separator = ";" if ";" in raw_team_roots else os.pathsep
        configured_team_roots = [
            path for path in (expand_path(value) for value in raw_team_roots.split(separator))
            if path is not None
        ]
    else:
        configured_team_roots = [
            path for path in (expand_path(value) for value in (raw.get("teams_general_dirs") or []))
            if path is not None
        ]
    team_general_roots = discover_team_general_roots(
        excel_file,
        extra_roots=configured_roots + configured_team_roots,
    )
    data_roots = _dedupe(_legacy_roots(platform) + configured_roots + team_general_roots)
    plan_roots = _dedupe(
        [p / "plan de saisie" for p in data_roots]
        + [p / "plan_de_saisie" for p in data_roots]
        + [p / "plan_de_saisie_preview" for p in data_roots]
    )
    backup_roots = _dedupe(
        [p / name for p in data_roots for name in ("backup", "back up", "backups", "back_ups")]
    )
    extra = _keyed_paths(raw.get("extra_source_backup_dirs"), list_values=True)

    return Settings(
        base_dir=BASE_DIR,
        config_file=CONFIG_FILE,
        raw=raw,
        excel_file=excel_file,
        excel_source_mode=excel_mode,
        platform_dir=platform,
        data_roots=data_roots,
        plan_roots=plan_roots,
        backup_roots=backup_roots,
        root_general_dirs=configured_roots,
        team_general_roots=team_general_roots,
        extra_source_backup_dirs=extra,
        pathforward_ppts=_keyed_paths(raw.get("pathforward_ppts")),
        plan_image_first=str(os.environ.get("PF_PLAN_IMAGE_FIRST", raw.get("plan_image_first", "1"))).casefold() not in {"0", "false", "no"},
        excel_poll_seconds=float(os.environ.get("PF_EXCEL_POLL_SECONDS", raw.get("excel_poll_seconds", 1.0))),
        excel_ready_interval=float(os.environ.get("PF_EXCEL_READY_INTERVAL_SECONDS", raw.get("excel_ready_interval_seconds", 0.35))),
        excel_stable_checks=int(os.environ.get("PF_EXCEL_STABLE_CHECKS", raw.get("excel_stable_checks", 2))),
        plan_preview_width=int(os.environ.get("PF_PLAN_PREVIEW_WIDTH", raw.get("plan_preview_width", 1200))),
        plan_preview_height=int(os.environ.get("PF_PLAN_PREVIEW_HEIGHT", raw.get("plan_preview_height", 675))),
        path_forward_slide_no=int(os.environ.get("PF_PATH_FORWARD_SLIDE_NO", raw.get("path_forward_slide_no", 2))),
        backup_scan_cache_ttl=float(os.environ.get("PF_BACKUP_SCAN_CACHE_TTL", raw.get("backup_scan_cache_ttl", 3.0))),
        host=str(os.environ.get("PF_HOST") or os.environ.get("HOST") or raw.get("host", "127.0.0.1")),
        port=int(os.environ.get("PF_PORT") or os.environ.get("PORT") or raw.get("port", 8050)),
        tls_cert=portable_path(os.environ.get("PF_TLS_CERT") or raw.get("tls_cert")),
        tls_key=portable_path(os.environ.get("PF_TLS_KEY") or raw.get("tls_key")),
        allow_insecure_network=str(
            os.environ.get("PF_ALLOW_INSECURE_NETWORK", raw.get("allow_insecure_network", "0"))
        ).casefold() in {"1", "true", "yes"},
    )
