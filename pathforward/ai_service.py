from __future__ import annotations

"""Assistant Path Forward sécurisé, orienté données et sans accès arbitraire.

Le chatbot ne reçoit jamais un chemin local et n'exécute ni Python fourni par
l'utilisateur, ni commande système. Les calculs sont réalisés par des fonctions
déterministes. Les données sont filtrées par AuthService avant toute recherche.
"""

import ast
import json
import math
import operator
import re
import shutil
import threading
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .ai_prompts import format_structured_answer
from .config import SUBSCOPE_PROJECT_OVERRIDE
from .utils import slug, to_number


MAX_QUESTION_CHARS = 1_200
MAX_REQUESTS_PER_MINUTE = 30

_CALCULATION_WORDS = {
    "calcul", "calcule", "calculer", "combien", "total", "somme",
    "moyenne", "minimum", "maximum", "ecart", "difference", "variation",
    "pourcentage", "compare", "comparaison", "versus", "vs",
}
_ANALYSIS_WORDS = {
    "analyse", "analyses", "analyser", "synthese", "syntheses",
    "resume", "resumes", "kpi", "indicateur", "indicateurs",
    "performance", "performances", "retard", "retards",
    "tendance", "tendances", "statut", "statuts", "situation", "situations",
}
_BACKUP_WORDS = {
    "backup", "backups", "sauvegarde", "sauvegardes", "justificatif",
    "justificatifs", "fichier_source", "fichiers_source",
}
_PLAN_PHRASES = {
    "plan_de_saisie", "plans_de_saisie", "ppt_plan", "pptx_plan",
    "slide_plan", "slides_plan",
}

_BINARY_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPERATORS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _format_number(value: float) -> str:
    if not math.isfinite(value):
        return "non calculable"
    if abs(value - round(value)) < 1e-9:
        return f"{int(round(value)):,}".replace(",", " ")
    return f"{value:,.2f}".replace(",", " ").replace(".", ",")


def _format_signed_number(value: float) -> str:
    text = _format_number(abs(float(value)))
    if value > 0:
        return "+" + text
    if value < 0:
        return "−" + text
    return "0"


def _format_signed_percent(value: float | None) -> str:
    if value is None or not math.isfinite(float(value)):
        return "non calculable"
    return f"{float(value):+.1f} %".replace("-", "−").replace(".", ",")


def _contains_slug(text: str, value: str) -> bool:
    if not text or not value:
        return False
    padded = f"_{text}_"
    return f"_{value}_" in padded


def _safe_arithmetic(expression: str) -> float:
    """Évalue uniquement des nombres et opérateurs arithmétiques simples."""

    tree = ast.parse(expression, mode="eval")

    def evaluate(node: ast.AST, depth: int = 0) -> float:
        if depth > 12:
            raise ValueError("Expression trop complexe.")
        if isinstance(node, ast.Expression):
            return evaluate(node.body, depth + 1)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            value = float(node.value)
            if not math.isfinite(value) or abs(value) > 1e15:
                raise ValueError("Nombre hors limite.")
            return value
        if isinstance(node, ast.BinOp) and type(node.op) in _BINARY_OPERATORS:
            left = evaluate(node.left, depth + 1)
            right = evaluate(node.right, depth + 1)
            if isinstance(node.op, ast.Pow) and (abs(right) > 10 or abs(left) > 1e6):
                raise ValueError("Puissance hors limite.")
            value = _BINARY_OPERATORS[type(node.op)](left, right)
            if not math.isfinite(value) or abs(value) > 1e18:
                raise ValueError("Résultat hors limite.")
            return value
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPERATORS:
            return _UNARY_OPERATORS[type(node.op)](evaluate(node.operand, depth + 1))
        raise ValueError("Expression non autorisée.")

    return evaluate(tree)


class AIService:
    """Chatbot hybride : calculs Python, outils métier et rédaction IA optionnelle."""

    def __init__(self, settings, excel, plan, backups, auth, ai_model=None):
        self.settings = settings
        self.excel = excel
        self.plan = plan
        self.backups = backups
        self.auth = auth
        self.ai_model = ai_model
        self._lock = threading.RLock()
        self._knowledge_signature: tuple[int, int] | None = None
        self._knowledge: list[dict[str, Any]] = []
        self._request_times: dict[str, list[float]] = {}
        self.knowledge_file = Path(settings.platform_dir) / "ai" / "knowledge.json"
        self.bundled_knowledge_file = (
            Path(settings.base_dir) / "bundled_assets" / "ai" / "knowledge.json"
        )
        self._ensure_knowledge_file()

    def _ensure_knowledge_file(self) -> None:
        self.knowledge_file.parent.mkdir(parents=True, exist_ok=True)
        if self.knowledge_file.exists():
            return
        if self.bundled_knowledge_file.exists():
            shutil.copy2(self.bundled_knowledge_file, self.knowledge_file)
            return
        self.knowledge_file.write_text(
            json.dumps({"version": 1, "entries": []}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _allow_request(self, user: dict[str, Any]) -> bool:
        key = str(user.get("email", "")).strip().casefold() or "anonymous"
        now = time.monotonic()
        with self._lock:
            recent = [stamp for stamp in self._request_times.get(key, []) if now - stamp < 60]
            if len(recent) >= MAX_REQUESTS_PER_MINUTE:
                self._request_times[key] = recent
                return False
            recent.append(now)
            self._request_times[key] = recent
            return True

    def _load_knowledge(self) -> list[dict[str, Any]]:
        try:
            stat = self.knowledge_file.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return []
        with self._lock:
            if signature == self._knowledge_signature:
                return list(self._knowledge)
            try:
                raw = json.loads(self.knowledge_file.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, json.JSONDecodeError):
                raw = {}
            entries: list[dict[str, Any]] = []
            for item in raw.get("entries", []) if isinstance(raw, dict) else []:
                if not isinstance(item, dict):
                    continue
                questions = item.get("questions", [])
                if isinstance(questions, str):
                    questions = [questions]
                questions = [str(value).strip() for value in questions if str(value).strip()]
                answer = str(item.get("answer", "")).strip()
                if questions and answer:
                    entries.append({
                        "id": str(item.get("id", "faq")),
                        "questions": questions[:30],
                        "answer": answer[:4_000],
                    })
            self._knowledge_signature = signature
            self._knowledge = entries
            return list(entries)

    @staticmethod
    def _visible_scopes(data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        scopes: list[tuple[str, dict[str, Any]]] = []
        for project in data.get("projects", []):
            project_label = str(project.get("label", ""))
            for sub in project.get("subs", []):
                if isinstance(sub, dict):
                    scopes.append((project_label, sub))
        return scopes

    @staticmethod
    def _exact_context_scope(
        scopes: list[tuple[str, dict[str, Any]]], project: str, sub: str
    ) -> tuple[str, dict[str, Any]] | None:
        if not project or not sub:
            return None
        return next((
            (project_label, scope)
            for project_label, scope in scopes
            if slug(project_label) == slug(project)
            and slug(scope.get("name")) == slug(sub)
        ), None)

    @staticmethod
    def _scope_aliases(scope_name: str) -> set[str]:
        canonical = slug(scope_name)
        aliases = {canonical}
        explicit = {
            "morocco": {"maroc"},
            "spain": {"espagne"},
            "germany": {"allemagne"},
            "france_jacob_delafon": {"france_jd", "jacob_delafon", "jd"},
            "france_sanijura": {"sanijura"},
            "pricing_optimization": {"pricing"},
            "strategic_sourcing": {"strategic"},
            "indirect_sourcing": {"indirect"},
            "supply_chain_cost_to_serve": {"supply_chain", "cost_to_serve"},
            "tangier": {"tanger"},
        }
        aliases.update(explicit.get(canonical, set()))
        return {value for value in aliases if value}

    def _resolve_scope(
        self,
        question: str,
        data: dict[str, Any],
        project: str,
        sub: str,
    ) -> tuple[tuple[str, dict[str, Any]] | None, bool]:
        scopes = self._visible_scopes(data)
        query_slug = slug(question)
        matches: list[tuple[int, str, dict[str, Any]]] = []
        for project_label, scope in scopes:
            aliases = self._scope_aliases(str(scope.get("name", "")))
            matched = [alias for alias in aliases if _contains_slug(query_slug, alias)]
            if matched:
                matches.append((max(len(alias) for alias in matched), project_label, scope))
        if matches:
            matches.sort(key=lambda item: item[0], reverse=True)
            return (matches[0][1], matches[0][2]), False

        # Empêcher une question explicite sur un périmètre non visible de
        # retomber silencieusement sur le sous-scope actuellement affiché.
        known_aliases = {
            alias for alias in SUBSCOPE_PROJECT_OVERRIDE
            if len(alias) >= 3 and alias not in {"all", "global"}
        }
        if any(_contains_slug(query_slug, alias) for alias in known_aliases):
            return None, True

        context = self._exact_context_scope(scopes, project, sub)
        if context:
            return context, False
        if len(scopes) == 1:
            return scopes[0], False
        return None, False

    @staticmethod
    def _scope_prompt(data: dict[str, Any]) -> str:
        names = [
            str(sub.get("name", ""))
            for project in data.get("projects", [])
            for sub in project.get("subs", [])
            if str(sub.get("name", ""))
        ]
        preview = ", ".join(names[:10])
        if len(names) > 10:
            preview += ", …"
        return (
            "Précisez le sous-projet dans votre question"
            + (f". Sous-projets disponibles : {preview}." if preview else ".")
        )

    @staticmethod
    def _navigation_action(project: str, sub: str, choice: str, label: str) -> dict[str, str]:
        return {
            "type": "navigate",
            "label": label,
            "project": project,
            "sub": sub,
            "choice": choice,
        }

    @staticmethod
    def _safe_context_text(value: Any, limit: int = 300) -> str:
        """Réduit une cellule avant de la transmettre au service IA."""

        text = " ".join(str(value or "").replace("\x00", " ").split())
        return text[:limit]

    @staticmethod
    def _header_by_alias(headers: list[str], aliases: tuple[str, ...]) -> str:
        """Trouve une colonne métier sans dépendre des espaces ou du pluriel."""

        by_slug = {slug(header): header for header in headers if slug(header)}
        for alias in aliases:
            if alias in by_slug:
                return by_slug[alias]
        for alias in aliases:
            for normalized, header in by_slug.items():
                if alias in normalized or normalized in alias:
                    return header
        return ""

    @staticmethod
    def _cell(raw_row: list[Any], positions: dict[str, int], header: str) -> Any:
        index = positions.get(header, -1)
        return raw_row[index] if 0 <= index < len(raw_row) else ""

    @staticmethod
    def _period_header(
        headers: list[str], required: tuple[str, ...], alternatives: tuple[str, ...] = ()
    ) -> str:
        for header in headers:
            normalized = slug(header)
            tokens = set(normalized.split("_"))
            if all(token in tokens for token in required):
                return header
        for alternative in alternatives:
            for header in headers:
                if slug(header) == alternative:
                    return header
        return ""

    @staticmethod
    def _numeric_comparison(
        kind: str,
        result_header: str,
        result_value: float | None,
        baseline_header: str,
        baseline_value: float | None,
    ) -> dict[str, Any] | None:
        """Calcule result - baseline sans interpréter le sens métier du KPI."""

        if result_value is None or baseline_value is None:
            return None
        gap = float(result_value) - float(baseline_value)
        percent = None
        if abs(float(baseline_value)) > 1e-12:
            percent = 100.0 * gap / abs(float(baseline_value))
        return {
            "kind": kind,
            "formula": f"{result_header} − {baseline_header}",
            "result_header": result_header,
            "result_value": round(float(result_value), 6),
            "baseline_header": baseline_header,
            "baseline_value": round(float(baseline_value), 6),
            "gap": round(gap, 6),
            "gap_percent_vs_baseline": round(percent, 2) if percent is not None else None,
        }

    @staticmethod
    def _comparison_sentence(label: str, comparison: dict[str, Any]) -> str:
        gap = float(comparison["gap"])
        gap_text = _format_number(gap)
        if gap > 0:
            gap_text = "+" + gap_text
        percentage = comparison.get("gap_percent_vs_baseline")
        percentage_text = ""
        if isinstance(percentage, (int, float)) and math.isfinite(float(percentage)):
            percentage_text = f" ({float(percentage):+.1f} % vs référence)".replace(".", ",")
        return (
            f"{label} — {comparison['result_header']} "
            f"{_format_number(float(comparison['result_value']))} vs "
            f"{comparison['baseline_header']} "
            f"{_format_number(float(comparison['baseline_value']))} : "
            f"écart {gap_text}{percentage_text}."
        )

    def _kpi_row_diagnostics(
        self, sub_data: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Produit des faits KPI comparables ligne par ligne.

        Les valeurs de KPI différents ne sont jamais additionnées pour conclure
        à une performance globale. Les comparaisons restent dans une même ligne.
        """

        headers = [self._safe_context_text(value, 120) for value in sub_data.get("headers", [])]
        positions = {header: index for index, header in enumerate(headers)}
        raw_rows = [list(row) for row in sub_data.get("rows", [])]

        project_header = self._header_by_alias(headers, ("name_of_project", "project"))
        main_target_header = self._header_by_alias(
            headers, ("main_target", "main_targets", "target_principal")
        )
        kpi_header = self._header_by_alias(
            headers, ("kpi", "kpi_name", "indicator", "indicateur")
        )
        responsible_header = self._header_by_alias(
            headers, ("responsable", "responsible", "owner")
        )
        unit_header = self._header_by_alias(
            headers, ("unit", "unite", "kpi_unit", "measurement_unit")
        )

        numeric_headers = [
            header for header in headers if self._column_values(sub_data, header)
        ][:20]
        comparison_headers = list(numeric_headers)

        year_2025 = self._period_header(
            comparison_headers, ("year", "2025"), ("2025", "actual_2025")
        )
        ytd_2026 = self._period_header(comparison_headers, ("ytd", "2026"))
        forecast_2026 = self._period_header(
            comparison_headers, ("2026", "forecast")
        )
        plan_2026 = self._period_header(comparison_headers, ("2026", "plan"))
        plan_2030 = self._period_header(comparison_headers, ("2030", "plan"))

        plan_year_headers: list[tuple[int, str]] = []
        for header in comparison_headers:
            normalized = slug(header)
            match = re.search(r"(?:^|_)(20\d{2})(?:_|$)", normalized)
            if match and "plan" in normalized.split("_"):
                plan_year_headers.append((int(match.group(1)), header))
        plan_year_headers.sort()

        important_headers: list[str] = []
        for header in (
            main_target_header,
            kpi_header,
            responsible_header,
            unit_header,
            *comparison_headers,
        ):
            if header and header not in important_headers:
                important_headers.append(header)

        missing_by_column: dict[str, int] = {header: 0 for header in important_headers}
        diagnostics: list[dict[str, Any]] = []
        rows_without_numeric_values = 0
        comparison_priority = {
            "forecast_vs_plan": 0,
            "ytd_vs_plan": 1,
            "plan_2026_vs_year_2025": 2,
            "plan_2030_vs_plan_2026": 3,
        }

        for row_index, raw_row in enumerate(raw_rows, 2):
            for header in important_headers:
                if not self._safe_context_text(self._cell(raw_row, positions, header), 300):
                    missing_by_column[header] += 1

            def text_value(header: str, limit: int = 220) -> str:
                return self._safe_context_text(
                    self._cell(raw_row, positions, header), limit
                ) if header else ""

            values: dict[str, float] = {}
            for header in numeric_headers:
                number = to_number(self._cell(raw_row, positions, header))
                if number is not None and math.isfinite(number):
                    values[header] = round(float(number), 6)
            if not values:
                rows_without_numeric_values += 1

            main_target = text_value(main_target_header)
            kpi_name = text_value(kpi_header)
            label = kpi_name or main_target or f"Ligne Excel {row_index}"

            comparisons: list[dict[str, Any]] = []

            def add_comparison(
                kind: str, result_header: str, baseline_header: str
            ) -> None:
                if not result_header or not baseline_header:
                    return
                item = self._numeric_comparison(
                    kind,
                    result_header,
                    values.get(result_header),
                    baseline_header,
                    values.get(baseline_header),
                )
                if item and not any(existing["formula"] == item["formula"] for existing in comparisons):
                    comparisons.append(item)

            add_comparison("forecast_vs_plan", forecast_2026, plan_2026)
            add_comparison("ytd_vs_plan", ytd_2026, plan_2026)
            add_comparison("plan_2026_vs_year_2025", plan_2026, year_2025)
            add_comparison("plan_2030_vs_plan_2026", plan_2030, plan_2026)
            comparisons.sort(key=lambda item: comparison_priority.get(item["kind"], 99))

            plan_series = [
                {"year": year, "header": header, "value": values[header]}
                for year, header in plan_year_headers
                if header in values
            ]
            trend = "insufficient_data"
            if len(plan_series) >= 2:
                deltas = [
                    float(plan_series[index]["value"]) - float(plan_series[index - 1]["value"])
                    for index in range(1, len(plan_series))
                ]
                tolerance = max(
                    1e-9,
                    max(abs(float(item["value"])) for item in plan_series) * 1e-6,
                )
                signs = [1 if value > tolerance else -1 if value < -tolerance else 0 for value in deltas]
                if all(value == 0 for value in signs):
                    trend = "stable"
                elif all(value >= 0 for value in signs) and any(value > 0 for value in signs):
                    trend = "increasing"
                elif all(value <= 0 for value in signs) and any(value < 0 for value in signs):
                    trend = "decreasing"
                else:
                    trend = "mixed"

            text_context: dict[str, str] = {}
            for header in headers:
                normalized = slug(header)
                if not any(token in normalized for token in ("status", "comment", "action", "risk", "issue")):
                    continue
                value = text_value(header, 320)
                if value:
                    text_context[header] = value
                if len(text_context) >= 5:
                    break

            diagnostics.append({
                "excel_row": row_index,
                "project": text_value(project_header, 160),
                "main_target": main_target,
                "kpi": kpi_name,
                "label": label,
                "responsible": text_value(responsible_header, 160),
                "unit": text_value(unit_header, 80),
                "values": values,
                "comparisons": comparisons,
                "plan_series": plan_series,
                "plan_trend": trend,
                "text_context": text_context,
                "missing_important_columns": [
                    header for header in important_headers
                    if not self._safe_context_text(self._cell(raw_row, positions, header), 300)
                ],
            })

        missing_sorted = [
            {"column": header, "missing_rows": count}
            for header, count in sorted(
                missing_by_column.items(), key=lambda item: (-item[1], item[0].casefold())
            )
            if count > 0
        ]
        # Donner d'abord un constat par KPI afin qu'une seule ligne très
        # renseignée ne monopolise pas toute la synthèse. Les autres écarts
        # viennent ensuite comme détails complémentaires.
        ytd_comparison_count = sum(
            1
            for diagnostic in diagnostics
            for comparison in diagnostic["comparisons"]
            if comparison["kind"] == "ytd_vs_plan"
        )
        primary_findings: list[tuple[float, int, str]] = []
        for order, diagnostic in enumerate(diagnostics):
            comparisons = list(diagnostic["comparisons"])
            if not comparisons:
                continue
            comparison = comparisons[0]
            percentage = comparison.get("gap_percent_vs_baseline")
            # Le pourcentage normalise mieux les échelles que l'écart brut.
            # Une référence nulle reste listée après les écarts comparables.
            score = abs(float(percentage)) if isinstance(percentage, (int, float)) else -1.0
            primary_findings.append((
                score,
                order,
                self._comparison_sentence(str(diagnostic["label"]), comparison),
            ))
        primary_findings.sort(key=lambda item: (-item[0], item[1]))
        findings = [item[2] for item in primary_findings[:12]]
        if len(findings) < 16:
            secondary_findings: list[tuple[float, int, str]] = []
            for order, diagnostic in enumerate(diagnostics):
                for comparison in list(diagnostic["comparisons"])[1:]:
                    percentage = comparison.get("gap_percent_vs_baseline")
                    score = (
                        abs(float(percentage))
                        if isinstance(percentage, (int, float))
                        else -1.0
                    )
                    secondary_findings.append((
                        score,
                        order,
                        self._comparison_sentence(
                            str(diagnostic["label"]), comparison
                        ),
                    ))
            secondary_findings.sort(key=lambda item: (-item[0], item[1]))
            findings.extend(
                item[2] for item in secondary_findings[: 16 - len(findings)]
            )

        facts = {
            "descriptor_columns": {
                "main_target": main_target_header,
                "kpi": kpi_header,
                "responsible": responsible_header,
                "unit": unit_header,
            },
            "numeric_columns": numeric_headers,
            "missing_by_column": missing_sorted[:16],
            "rows_without_numeric_values": rows_without_numeric_values,
            "notable_row_comparisons": findings,
            "ytd_vs_annual_plan_comparison_count": ytd_comparison_count,
            "comparison_rule": (
                "Chaque écart est calculé dans une même ligne KPI. "
                "Aucun total multi-KPI ne sert à conclure à une performance globale."
            ),
        }
        return diagnostics[:60], facts

    def _scope_llm_context(
        self,
        scope: tuple[str, dict[str, Any]],
        updated: str,
        context_type: str = "kpi_analysis",
    ) -> dict[str, Any]:
        """Construit un contexte limité au seul sous-projet déjà autorisé."""

        project, sub_data = scope
        sub = str(sub_data.get("name", ""))
        header_pairs = [
            (index, self._safe_context_text(value, 120))
            for index, value in enumerate(sub_data.get("headers", []))
        ]
        header_pairs = [(index, value) for index, value in header_pairs if value][:40]
        headers = [value for _index, value in header_pairs]
        rows: list[dict[str, str]] = []
        for raw_row in list(sub_data.get("rows", []))[:60]:
            record: dict[str, str] = {}
            for index, header in header_pairs:
                value = raw_row[index] if index < len(raw_row) else ""
                text = self._safe_context_text(value, 220)
                if text:
                    record[header] = text
            if record:
                rows.append(record)

        kpi = sub_data.get("kpi", {}) or {}
        totals: dict[str, float] = {}
        for name, value in (kpi.get("totals", {}) or {}).items():
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(number):
                totals[self._safe_context_text(name, 120)] = number

        column_statistics: dict[str, dict[str, float | int]] = {}
        for header in headers:
            values = self._column_values(sub_data, header)
            if not values:
                continue
            column_statistics[header] = {
                "count": len(values),
                "total": round(sum(values), 6),
                "average": round(sum(values) / len(values), 6),
                "minimum": round(min(values), 6),
                "maximum": round(max(values), 6),
            }
            if len(column_statistics) >= 16:
                break

        row_diagnostics, analysis_facts = self._kpi_row_diagnostics(sub_data)

        return {
            "context_type": context_type,
            "project": self._safe_context_text(project, 160),
            "subproject": self._safe_context_text(sub, 160),
            "source": "Excel Teams/OneDrive synchronisé et filtré par les droits du compte",
            "last_excel_update": self._safe_context_text(updated, 40),
            "python_facts": {
                "row_count": len(list(sub_data.get("rows", []))),
                "fill_rate_percent": int(kpi.get("fillRate", 0) or 0),
                "responsibles": [
                    self._safe_context_text(value, 160)
                    for value in list(kpi.get("responsables", []) or [])[:8]
                    if self._safe_context_text(value, 160)
                ],
                "totals": totals,
                "column_statistics": column_statistics,
                "kpi_analysis": analysis_facts,
            },
            "columns": headers,
            "kpi_rows": rows,
            "row_diagnostics": row_diagnostics,
            "rows_truncated": len(list(sub_data.get("rows", []))) > len(rows),
        }

    @staticmethod
    def _requested_item_count(question: str, fallback: int = 3) -> int:
        """Extrait un nombre de résultats demandé, sans dépasser l'interface."""

        normalized = slug(question)
        word_numbers = {
            "un": 1, "une": 1, "deux": 2, "trois": 3,
            "quatre": 4, "cinq": 5, "six": 6,
        }
        for word, value in word_numbers.items():
            if _contains_slug(normalized, word):
                return value
        match = re.search(r"(?:^|\D)([1-6])(?:\D|$)", str(question or ""))
        if match:
            return int(match.group(1))
        return max(1, min(6, int(fallback or 3)))

    @staticmethod
    def _kpi_direction(label: str) -> str:
        """Déduit un sens uniquement pour quelques KPI non ambigus."""

        normalized = slug(label)
        higher_is_better = {
            "sales", "revenue", "turnover", "margin", "profit", "volume",
            "productivity", "service_level", "fill_rate", "completion",
            "savings", "growth", "market_share", "otif", "otd", "accuracy",
        }
        lower_is_better = {
            "cost", "costs", "defect", "defects", "scrap", "complaint",
            "complaints", "delay", "delays", "lead_time", "cycle_time",
            "downtime", "absenteeism", "waste",
        }
        tokens = set(normalized.split("_"))
        if tokens & higher_is_better or any(_contains_slug(normalized, item) for item in higher_is_better if "_" in item):
            return "higher"
        if tokens & lower_is_better or any(_contains_slug(normalized, item) for item in lower_is_better if "_" in item):
            return "lower"
        return "unknown"

    def _analysis_profile(
        self,
        question: str,
        diagnostics: list[dict[str, Any]],
        focus_hint: str = "",
        limit_hint: int = 0,
    ) -> dict[str, Any]:
        """Transforme la question en contrat d'analyse précis et déterministe."""

        normalized = slug(question)
        tokens = set(normalized.split("_"))
        allowed = {
            "overview", "top_gaps", "below_plan", "above_plan", "improvement",
            "missing_data", "threshold", "trends", "alerts", "actions",
            "evidence", "limits", "specific_kpi",
        }
        # Les mots explicites de la question font autorité. Le focus proposé
        # par le LLM planner n'est qu'un repli : il ne doit jamais transformer
        # « données manquantes », « tendances » ou « actions » en vue générale.
        planner_focus = str(focus_hint or "").strip().casefold()
        if planner_focus not in allowed:
            planner_focus = ""
        focus = ""

        matched_labels: list[str] = []
        for diagnostic in diagnostics:
            label = str(diagnostic.get("label") or "").strip()
            label_slug = slug(label)
            if label_slug and len(label_slug) >= 3 and _contains_slug(normalized, label_slug):
                matched_labels.append(label)

        percent_match = re.search(r"(\d+(?:[.,]\d+)?)\s*%", str(question or ""))
        threshold = float(percent_match.group(1).replace(",", ".")) if percent_match else None

        if not focus:
            if matched_labels:
                focus = "specific_kpi"
            elif (
                tokens & {"manquant", "manquante", "manquants", "manquantes", "vide", "vides", "incomplet", "incomplete", "incompletes", "insuffisant", "insuffisante", "insuffisants", "insuffisantes", "renseigne"}
                or "pas_assez_de_donnees" in normalized
                or "aucune_valeur" in normalized
                or "donnees_non_renseignees" in normalized
            ):
                focus = "missing_data"
            elif tokens & {"limite", "limites", "fiable", "fiabilite", "conclure", "possible", "possibilite"}:
                focus = "limits"
            elif tokens & {"preuve", "preuves", "source", "sources", "base", "bases", "justification", "faits"}:
                focus = "evidence"
            elif tokens & {"action", "actions", "recommandation", "recommandations", "propose", "proposes", "priorite", "priorites"}:
                focus = "actions"
            elif tokens & {"tendance", "tendances", "trajectoire", "trajectoires", "pluriannuel", "pluriannuelle"}:
                focus = "trends"
            elif threshold is not None and tokens & {"depasse", "depassent", "seuil", "superieur", "superieure", "superieurs", "superieures"}:
                focus = "threshold"
            elif (tokens & {"amelioration", "ameliore", "progression", "progresse", "hausse"}) and "2025" in tokens:
                focus = "improvement"
            elif (tokens & {"inferieur", "inferieure", "inferieurs", "inferieures", "dessous", "sous"}) and "plan" in tokens:
                focus = "below_plan"
            elif tokens & {"meilleur", "meilleurs", "favorable", "favorables"}:
                focus = "above_plan"
            elif tokens & {"classe", "classer", "classement", "top"} or (
                bool(tokens & {"ecart", "ecarts"})
                and bool(tokens & {"principal", "principaux", "grand", "grands", "important", "importants"})
            ):
                focus = "top_gaps"
            elif tokens & {"alerte", "alertes", "risque", "risques", "preoccupant", "preoccupante", "retard", "critique"}:
                focus = "alerts"
            else:
                focus = "overview"

        # Le planner aide seulement lorsqu'aucun signal précis n'a été détecté
        # localement. Ainsi Python garde le contrôle du sens de la question.
        if focus == "overview" and planner_focus and planner_focus != "overview":
            focus = planner_focus

        count = self._requested_item_count(question, limit_hint or 3)
        is_follow_up = (
            normalized.startswith("et_")
            or bool(tokens & {"cela", "ca", "aussi", "meme", "resultat", "precedent", "dessus"})
            or len(tokens) <= 3 and bool(tokens & {"ici", "maintenant"})
        )
        return {
            "focus": focus,
            "limit": count,
            "threshold_percent": threshold,
            "matched_labels": matched_labels[:4],
            "is_follow_up": is_follow_up,
            "question": self._safe_context_text(question, 500),
        }

    def _comparison_entries(
        self, diagnostics: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for diagnostic in diagnostics:
            label = str(diagnostic.get("label") or "Ligne KPI").strip()
            direction = self._kpi_direction(label)
            for comparison in list(diagnostic.get("comparisons", []) or []):
                try:
                    gap = float(comparison.get("gap"))
                except (TypeError, ValueError):
                    continue
                percentage = comparison.get("gap_percent_vs_baseline")
                pct = float(percentage) if isinstance(percentage, (int, float)) else None
                baseline_slug = slug(comparison.get("baseline_header", ""))
                is_plan_reference = "plan" in baseline_slug.split("_")
                classification = "neutral"
                if is_plan_reference and direction != "unknown":
                    favorable = (direction == "higher" and gap >= 0) or (direction == "lower" and gap <= 0)
                    classification = "positive" if favorable else "negative"
                score = abs(pct) if pct is not None else abs(gap)
                entries.append({
                    "label": label,
                    "label_slug": slug(label),
                    "kind": str(comparison.get("kind") or ""),
                    "gap": gap,
                    "percent": pct,
                    "score": score,
                    "is_plan_reference": is_plan_reference,
                    "classification": classification,
                    "sentence": self._comparison_sentence(label, comparison),
                })
        entries.sort(key=lambda item: (-float(item["score"]), str(item["label"]).casefold()))
        return entries

    def _status_evidence(
        self, diagnostics: list[dict[str, Any]]
    ) -> tuple[list[str], list[str]]:
        positives: list[str] = []
        risks: list[str] = []
        positive_words = {"completed", "achieved", "on_track", "done", "green", "termine", "atteint", "conforme"}
        risk_words = {"risk", "issue", "delay", "late", "blocked", "off_track", "retard", "bloque", "critique", "rouge"}
        for diagnostic in diagnostics:
            label = str(diagnostic.get("label") or "KPI").strip()
            for header, raw_value in (diagnostic.get("text_context", {}) or {}).items():
                value = self._safe_context_text(raw_value, 260)
                combined = slug(f"{header} {value}")
                if any(_contains_slug(combined, word) for word in risk_words):
                    risks.append(f"{label} — {header} : {value}.")
                elif any(_contains_slug(combined, word) for word in positive_words):
                    positives.append(f"{label} — {header} : {value}.")
        return positives[:6], risks[:6]

    def _question_specific_kpi_payload(
        self,
        question: str,
        context: dict[str, Any],
        sub: str,
        updated: str,
        focus_hint: str = "",
        limit_hint: int = 0,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        diagnostics = list(context.get("row_diagnostics", []) or [])
        facts = context.get("python_facts", {}).get("kpi_analysis", {}) or {}
        profile = self._analysis_profile(question, diagnostics, focus_hint, limit_hint)
        focus = str(profile["focus"])
        limit = int(profile["limit"])
        comparisons = self._comparison_entries(diagnostics)
        matched = {slug(value) for value in profile.get("matched_labels", [])}
        if matched:
            comparisons = [item for item in comparisons if item["label_slug"] in matched]

        selected: list[dict[str, Any]] = []
        if focus == "below_plan":
            selected = [item for item in comparisons if item["is_plan_reference"] and item["gap"] < 0]
        elif focus == "above_plan":
            selected = [item for item in comparisons if item["is_plan_reference"] and item["gap"] > 0]
        elif focus == "improvement":
            selected = [
                item for item in comparisons
                if item["gap"] > 0 and (
                    item["kind"] == "plan_2026_vs_year_2025"
                    or "2025" in item["sentence"] and "2026" in item["sentence"]
                )
            ]
        elif focus == "threshold":
            threshold = float(profile.get("threshold_percent") or 0)
            selected = [item for item in comparisons if item["percent"] is not None and abs(float(item["percent"])) >= threshold]
        elif focus == "alerts":
            selected = [item for item in comparisons if item["classification"] == "negative"]
            if not selected:
                selected = [item for item in comparisons if item["is_plan_reference"] and item["gap"] < 0]
        elif focus in {"top_gaps", "overview", "evidence", "actions", "specific_kpi"}:
            selected = list(comparisons)

        # Un constat principal par KPI évite qu'une seule ligne monopolise la réponse.
        distinct: list[dict[str, Any]] = []
        seen_labels: set[str] = set()
        for item in selected:
            if item["label_slug"] in seen_labels and focus not in {"specific_kpi", "evidence"}:
                continue
            seen_labels.add(item["label_slug"])
            distinct.append(item)
            if len(distinct) >= limit:
                break
        selected = distinct

        missing_sentences: list[str] = []
        for diagnostic in diagnostics:
            missing_columns = list(diagnostic.get("missing_important_columns", []) or [])
            if not missing_columns:
                continue
            label = str(diagnostic.get("label") or f"Ligne {diagnostic.get('excel_row', '')}").strip()
            columns = ", ".join(str(value) for value in missing_columns[:4])
            missing_sentences.append(f"{label} — données manquantes : {columns}.")
            if len(missing_sentences) >= limit:
                break

        trend_sentences: list[str] = []
        trend_records: list[dict[str, Any]] = []
        trend_names = {
            "increasing": "hausse continue", "decreasing": "baisse continue",
            "stable": "stabilité", "mixed": "profil interannuel irrégulier",
        }
        for diagnostic in diagnostics:
            trend = str(diagnostic.get("plan_trend") or "")
            series = list(diagnostic.get("plan_series", []) or [])
            if trend not in trend_names or len(series) < 2:
                continue
            first, last = series[0], series[-1]
            first_value = float(first["value"])
            last_value = float(last["value"])
            delta = last_value - first_value
            delta_percent = (100.0 * delta / abs(first_value)) if abs(first_value) > 1e-12 else None
            maximum = max(series, key=lambda item: float(item["value"]))
            minimum = min(series, key=lambda item: float(item["value"]))
            amplitude = float(maximum["value"]) - float(minimum["value"])
            label = str(diagnostic.get("label") or "KPI")
            unit = str(diagnostic.get("unit") or "").strip()
            unit_suffix = f" {unit}" if unit else ""
            sentence = (
                f"{label} — {first['year']} Plan : {_format_number(first_value)}{unit_suffix} ; "
                f"{last['year']} Plan : {_format_number(last_value)}{unit_suffix} ; "
                f"variation nette : {_format_signed_number(delta)}{unit_suffix} "
                f"({_format_signed_percent(delta_percent)}). "
                f"Lecture de trajectoire : {trend_names[trend]}"
            )
            if trend == "mixed":
                sentence += (
                    f", avec un maximum de {_format_number(float(maximum['value']))}{unit_suffix} en {maximum['year']} "
                    f"et un minimum de {_format_number(float(minimum['value']))}{unit_suffix} en {minimum['year']} "
                    f"(amplitude {_format_number(amplitude)}{unit_suffix})"
                )
            sentence += "."
            trend_records.append({
                "label": label,
                "delta": delta,
                "delta_percent": delta_percent,
                "trend": trend,
                "sentence": sentence,
            })

        # Pour une lecture de data analyst, afficher en priorité les variations
        # relatives les plus importantes, sans mélanger les unités entre KPI.
        trend_records.sort(
            key=lambda item: (
                -abs(float(item["delta_percent"]))
                if isinstance(item.get("delta_percent"), (int, float))
                else -abs(float(item.get("delta") or 0.0))
            )
        )
        trend_sentences = [item["sentence"] for item in trend_records[:limit]]

        status_positives, status_risks = self._status_evidence(diagnostics)
        strengths: list[str] = []
        risks: list[str] = []
        observations: list[str] = []
        actions: list[str] = []
        action_evidence: list[dict[str, str]] = []
        limits: list[str] = []

        if focus == "missing_data":
            risks = missing_sentences[:limit]
        elif focus == "trends":
            observations = trend_sentences[:limit]
            if trend_records:
                increasing = sum(1 for item in trend_records if float(item["delta"]) > 0)
                decreasing = sum(1 for item in trend_records if float(item["delta"]) < 0)
                stable_net = len(trend_records) - increasing - decreasing
                direction_parts = []
                if decreasing:
                    direction_parts.append(f"{decreasing} en recul")
                if increasing:
                    direction_parts.append(f"{increasing} en progression")
                if stable_net:
                    direction_parts.append(f"{stable_net} stable en valeur nette")
                direction_summary = ", ".join(direction_parts)
                strongest = trend_records[0]
                strongest_pct = strongest.get("delta_percent")
                strongest_change = (
                    _format_signed_percent(float(strongest_pct))
                    if isinstance(strongest_pct, (int, float))
                    else _format_signed_number(float(strongest.get("delta") or 0.0))
                )
                summary = (
                    f"Entre le premier et le dernier plan disponible, {direction_summary}. "
                    f"La variation relative la plus marquée concerne {strongest['label']} ({strongest_change})."
                )
                limits.append(
                    "Les colonnes analysées sont des valeurs de planification ; elles ne mesurent ni le réalisé ni la probabilité d'atteinte."
                )
        elif focus == "limits":
            if int(facts.get("ytd_vs_annual_plan_comparison_count", 0) or 0):
                limits.append("YTD 2026 est une valeur à date ; son écart avec le plan annuel ne prédit pas la clôture.")
            limits.append("Le sens favorable ou défavorable d'un KPI reste indéterminé lorsqu'aucune règle métier n'est fournie.")
            limits.append("Les KPI de natures ou d'unités différentes ne sont jamais additionnés pour conclure à une performance globale.")
            limits = limits[:limit]
        elif focus == "actions":
            if missing_sentences:
                sentence = "Compléter les cellules manquantes des KPI identifiés avant la prochaine validation."
                actions.append(sentence)
                action_evidence.append({"label": "données manquantes", "classification": "positive", "sentence": sentence})
            for item in selected[:limit]:
                sentence = f"Vérifier {item['label']} avec le responsable métier et documenter la cause de l'écart observé."
                actions.append(sentence)
                action_evidence.append({"label": item["label"], "classification": "positive", "sentence": sentence})
            actions = actions[:limit]
            action_evidence = action_evidence[:limit]
        else:
            for item in selected:
                if item["classification"] == "positive":
                    strengths.append(item["sentence"])
                elif item["classification"] == "negative":
                    risks.append(item["sentence"])
                else:
                    observations.append(item["sentence"])
            if focus == "alerts":
                risks = (status_risks + risks + missing_sentences)[:limit]
                observations = observations[: max(0, limit - len(risks))]
            else:
                strengths = (status_positives + strengths)[:limit]
                risks = (status_risks + risks)[:limit]
                observations = observations[:limit]

        if focus == "overview":
            if missing_sentences:
                risks = (risks + missing_sentences[:1])[:2]
            if selected:
                actions.append("Vérifier les écarts les plus élevés avec les responsables des KPI concernés.")
            limits.append("Les KPI hétérogènes ne sont pas additionnés pour conclure à une performance globale.")
        elif focus in {"below_plan", "above_plan", "improvement", "threshold", "top_gaps", "specific_kpi"} and selected:
            actions.append("Valider le sens métier et la cause des écarts sélectionnés avant toute décision.")

        title_map = {
            "overview": f"Analyse KPI — {sub}",
            "top_gaps": f"Principaux écarts — {sub}",
            "below_plan": f"KPI sous le plan — {sub}",
            "above_plan": f"KPI au-dessus du plan — {sub}",
            "improvement": f"Progressions depuis 2025 — {sub}",
            "missing_data": f"Données manquantes — {sub}",
            "threshold": f"Écarts au-dessus du seuil — {sub}",
            "trends": f"Tendances pluriannuelles — {sub}",
            "alerts": f"Alertes KPI — {sub}",
            "actions": f"Actions prioritaires — {sub}",
            "evidence": f"Preuves chiffrées — {sub}",
            "limits": f"Limites de l'analyse — {sub}",
            "specific_kpi": f"Analyse ciblée — {sub}",
        }
        count_found = len(selected)
        if focus == "overview":
            row_count = int(context.get("python_facts", {}).get("row_count", 0) or 0)
            fill_rate = int(context.get("python_facts", {}).get("fill_rate_percent", 0) or 0)
            summary = f"{row_count} ligne(s) KPI, taux de remplissage {fill_rate} %."
        elif focus == "missing_data":
            summary = f"{len(missing_sentences)} KPI ou ligne(s) présentent des informations importantes manquantes."
        elif focus == "trends":
            if not trend_records:
                summary = "Aucune trajectoire pluriannuelle exploitable n'a été trouvée dans les colonnes Plan disponibles."
        elif focus == "limits":
            summary = "La réponse présente uniquement les limites qui empêchent une conclusion fiable."
        elif focus == "actions":
            summary = "Les actions ci-dessous ciblent uniquement les contrôles nécessaires à partir des données disponibles."
        elif focus == "alerts":
            summary = f"{len(risks)} alerte(s) prouvée(s) ou écart(s) négatif(s) à contrôler ont été identifiés."
        else:
            summary = f"{count_found} résultat(s) correspondent précisément au critère demandé."
        if updated and focus == "overview":
            summary += f" Source Excel mise à jour le {updated}."

        if not any((strengths, observations, risks, actions, limits)):
            observations = ["Aucun résultat ne correspond exactement au critère demandé dans les données disponibles."]

        selected_evidence = [
            {
                "label": item["label"],
                "classification": item["classification"],
                "sentence": item["sentence"],
            }
            for item in selected
        ]
        if focus == "missing_data":
            selected_evidence = [{"label": "donnée manquante", "classification": "negative", "sentence": value} for value in missing_sentences[:limit]]
        elif focus == "trends":
            selected_evidence = [{"label": "tendance", "classification": "neutral", "sentence": value} for value in trend_sentences[:limit]]
        elif focus == "limits":
            selected_evidence = [{"label": "limite", "classification": "neutral", "sentence": value} for value in limits]
        elif focus == "actions":
            selected_evidence = action_evidence

        payload = {
            "title": title_map.get(focus, f"Analyse KPI — {sub}"),
            "summary": summary,
            "strengths": strengths[:2],
            "observations": observations[:limit],
            "risks": risks[:limit],
            "actions": actions[:2],
            "limits": limits[:2],
            "clarification": "",
            "confidence": "high" if selected_evidence or focus in {"limits", "actions"} else "medium",
        }
        profile["found_count"] = len(selected_evidence)
        profile["response_contract"] = (
            "Répondre uniquement au focus demandé, sans ajouter le résumé générique des principaux écarts."
        )
        context["question_profile"] = profile
        context["selected_evidence"] = selected_evidence
        context["response_contract"] = {
            "focus": focus,
            "max_items": limit,
            "use_only_selected_evidence_first": True,
            "forbidden": [
                "répéter systématiquement le nombre de lignes",
                "ajouter des écarts sans rapport avec la question",
                "réutiliser la réponse précédente",
            ],
        }
        return payload, profile

    def _apply_ai_model(
        self,
        result: dict[str, Any],
        question: str,
        context: dict[str, Any],
        history: Any = None,
    ) -> dict[str, Any]:
        """Améliore la forme, mais refuse une réponse IA hors sujet ou répétitive."""

        context_type = str(context.get("context_type") or "")
        # Les analyses KPI et Plan sont déjà calculées et rédigées par Python.
        # Ne pas les envoyer à Qwen évite les rubriques génériques, garantit que
        # chaque phrase reste prouvée et supprime un second temps d'inférence CPU.
        if context_type in {"kpi_analysis", "plan_analysis"}:
            result["mode"] = "python-data-analyst"
            return result
        if self.ai_model is None:
            return result
        profile = context.get("question_profile", {}) or {}
        # Les réponses précédentes ne sont transmises que pour une vraie relance.
        # Cela évite que Gemini recycle la même synthèse pour des questions indépendantes.
        model_history = history if bool(profile.get("is_follow_up")) else None
        try:
            generated = self.ai_model.answer(
                question,
                context,
                self._load_knowledge(),
                history=model_history,
            )
        except Exception:
            generated = None
        if not generated or not str(generated.get("answer", "")).strip():
            return result

        generated_answer = str(generated["answer"]).strip()
        if context_type == "kpi_analysis":
            normalized = slug(generated_answer)
            focus = str(profile.get("focus") or "overview")
            evidence = list(context.get("selected_evidence", []) or [])
            evidence_labels = [
                slug(item.get("label", ""))
                for item in evidence
                if slug(item.get("label", "")) not in {"", "action", "limite", "tendance", "donnee_manquante"}
            ]
            label_hit = any(label in normalized for label in evidence_labels)
            keyword_requirements = {
                "missing_data": {"manquant", "vide", "incomplet"},
                "trends": {"tendance", "trajectoire", "croissante", "decroissante", "stable"},
                "actions": {"verifier", "completer", "valider", "controler", "documenter"},
                "limits": {"limite", "permet", "conclure", "prediction"},
                "alerts": {"alerte", "risque", "ecart", "manquant", "retard"},
            }
            keyword_hit = any(
                token in normalized
                for token in keyword_requirements.get(focus, set())
            )
            # Si des KPI précis ont été sélectionnés, leur nom doit apparaître :
            # un simple mot comme « valider » ou « risque » ne suffit pas.
            evidence_respected = label_hit if evidence_labels else keyword_hit
            # Si le modèle ignore les preuves sélectionnées ou répond avec son résumé
            # habituel, Python conserve la réponse ciblée déjà calculée.
            if evidence and not evidence_respected:
                generated_answer = str(result.get("answer", "")).strip()
            elif focus != "overview" and "taux_de_remplissage" in normalized and not evidence_respected:
                generated_answer = str(result.get("answer", "")).strip()
        elif context_type == "plan_analysis":
            normalized = slug(generated_answer)
            focus = str(profile.get("focus") or "overview")
            page_number = profile.get("page_number")
            focus_requirements = {
                "objectives": {"objectif", "objective"},
                "progress": {"progres", "accomplissement", "realisation"},
                "risks": {"risque", "issue", "probleme"},
                "next_steps": {"prochaine", "action", "goal", "etape"},
                "alignment": {"objectif", "progres"},
                "per_page": {"page"},
                "specific_page": {"page"},
                "overview": {"page"},
            }
            required = focus_requirements.get(focus, {"page"})
            if focus == "alignment":
                valid = all(token in normalized for token in required)
            else:
                valid = any(token in normalized for token in required)
            if page_number is not None:
                valid = valid and str(page_number) in generated_answer
            if not valid:
                generated_answer = str(result.get("answer", "")).strip()

        result["answer"] = generated_answer
        result["mode"] = str(generated.get("mode") or "cloud-api")
        result["model"] = str(generated.get("model") or "")
        return result

    @staticmethod
    def _history_waits_for_comparison(history: Any) -> bool:
        if not isinstance(history, list):
            return False
        for item in reversed(history[-4:]):
            if not isinstance(item, dict) or str(item.get("role", "")).casefold() != "assistant":
                continue
            text = slug(item.get("content", ""))
            return "deux_colonnes" in text or "quelle_seconde_colonne" in text
        return False

    def _answer_plan(self, scope: tuple[str, dict[str, Any]] | None) -> dict[str, Any]:
        if not scope:
            return {"intent": "plan", "answer": "Je peux afficher un plan, mais le sous-projet doit être précisé."}
        project, sub_data = scope
        sub = str(sub_data.get("name", ""))
        try:
            data = self.plan.slides(project, sub, refresh=False)
        except Exception:
            data = {"sourceMode": "none", "slides": [], "detectedSlides": []}
        if data.get("noPlan"):
            answer = str(data.get("message") or f"Pas de Plan de saisie dédié pour {sub}.")
        else:
            slides = data.get("slides", []) or []
            detected = data.get("detectedSlides", []) or []
            count = len(slides) or len(detected)
            mode = str(data.get("sourceMode", "none"))
            if count:
                source = "PPT Teams/OneDrive" if mode in {"ppt", "teams", "powerpoint"} else "preview disponible"
                answer = f"{count} page(s) de Plan de saisie trouvée(s) pour {sub} — source : {source}."
            elif mode == "none":
                answer = f"Aucun Plan de saisie Teams/OneDrive n’est disponible pour {sub}."
            else:
                answer = str(data.get("message") or f"Le PPT de {sub} est détecté, mais aucune preview n’est disponible.")
            if data.get("updated"):
                answer += f" Dernière mise à jour : {data['updated']}."
        return {
            "intent": "plan",
            "answer": answer,
            "project": project,
            "sub": sub,
            "actions": [self._navigation_action(project, sub, "plan", "Afficher le Plan de saisie")],
        }

    @staticmethod
    def _compact_plan_values(values: list[str], limit: int = 420) -> str:
        points: list[str] = []
        seen: set[str] = set()
        heading_slugs = {
            "objectives",
            "accomplishments_and_progress_this_period",
            "key_risks_issues",
            "goals_for_next_period",
        }
        for value in values:
            for raw_line in str(value or "").splitlines():
                line = " ".join(raw_line.split()).strip(" •·▪◦-–—")
                key = slug(line)
                if not key or key in heading_slugs or key in seen:
                    continue
                seen.add(key)
                points.append(line)
        text = " • ".join(points)
        if len(text) > limit:
            text = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
        return text

    def _plan_question_profile(self, question: str) -> dict[str, Any]:
        normalized = slug(question)
        tokens = set(normalized.split("_"))
        page_match = re.search(r"(?:page|slide)\s*(\d{1,2})", str(question or ""), re.IGNORECASE)
        page_number = int(page_match.group(1)) if page_match else None
        if page_number is not None:
            focus = "specific_page"
        elif tokens & {"risque", "risques", "issue", "issues", "probleme", "problemes"}:
            focus = "risks"
        elif tokens & {"objectif", "objectifs", "objective", "objectives"} and tokens & {"compare", "comparaison", "progres", "progression"}:
            focus = "alignment"
        elif tokens & {"accomplissement", "accomplissements", "progres", "progression", "realisation", "realisations"}:
            focus = "progress"
        elif tokens & {"objectif", "objectifs", "objective", "objectives"}:
            focus = "objectives"
        elif tokens & {"prochaine", "prochain", "goals", "action", "actions", "decision", "decisions"}:
            focus = "next_steps"
        elif "chaque_page" in normalized or "page_par_page" in normalized:
            focus = "per_page"
        else:
            focus = "overview"
        requested_limit = self._requested_item_count(question, 3)
        if focus == "per_page":
            requested_limit = 6
        return {
            "focus": focus,
            "page_number": page_number,
            "limit": requested_limit,
            "is_follow_up": normalized.startswith("et_") or bool(tokens & {"cela", "aussi", "meme", "cette", "ce"}),
            "question": self._safe_context_text(question, 500),
        }

    def _plan_structured_payload(
        self, slides: list[dict[str, Any]], sub: str, profile: dict[str, Any]
    ) -> tuple[dict[str, Any], list[dict[str, str]]]:
        focus = str(profile.get("focus") or "overview")
        limit = int(profile.get("limit") or 3)
        page_number = profile.get("page_number")
        selected_slides = [
            slide for slide in slides
            if page_number is None or int(slide.get("slideNo") or 0) == int(page_number)
        ]
        section_map = {
            "Objectives": "objective",
            "Accomplishments and progress this period": "progress",
            "Key Risks & Issues": "risk",
            "Goals for Next Period": "next_step",
        }
        facts: list[dict[str, str]] = []
        for slide in selected_slides:
            page = int(slide.get("slideNo") or 0)
            for heading, values in (slide.get("sections", {}) or {}).items():
                kind = section_map.get(str(heading), "other")
                for value in list(values or []):
                    text = self._safe_context_text(value, 360)
                    if text:
                        facts.append({"page": str(page), "kind": kind, "text": text})
            for value in list(slide.get("other", []) or []):
                text = self._safe_context_text(value, 360)
                if text:
                    facts.append({"page": str(page), "kind": "other", "text": text})

        def sentence(item: dict[str, str], prefix: str = "") -> str:
            lead = f"Page {item['page']} — "
            if prefix:
                lead += prefix + " : "
            return lead + item["text"].rstrip(". ") + "."

        strengths: list[str] = []
        observations: list[str] = []
        risks: list[str] = []
        actions: list[str] = []
        limits: list[str] = []

        if focus == "objectives":
            observations = [sentence(item, "objectif") for item in facts if item["kind"] == "objective"][:limit]
        elif focus == "progress":
            strengths = [sentence(item, "progrès") for item in facts if item["kind"] == "progress"][:limit]
        elif focus == "risks":
            risks = [sentence(item, "risque") for item in facts if item["kind"] == "risk"][:limit]
        elif focus == "next_steps":
            actions = [sentence(item, "prochaine étape") for item in facts if item["kind"] == "next_step"][:limit]
        elif focus == "alignment":
            for slide in selected_slides:
                page = str(int(slide.get("slideNo") or 0))
                objectives = [item for item in facts if item["page"] == page and item["kind"] == "objective"]
                progress = [item for item in facts if item["page"] == page and item["kind"] == "progress"]
                if objectives and progress:
                    observations.append(
                        f"Page {page} — objectif : {objectives[0]['text'].rstrip('. ')} ; progrès : {progress[0]['text'].rstrip('. ')}."
                    )
                elif objectives:
                    risks.append(
                        f"Page {page} — l'objectif « {objectives[0]['text'].rstrip('. ')} » ne possède aucun progrès textuel renseigné."
                    )
                if len(observations) + len(risks) >= limit:
                    break
        elif focus == "per_page":
            for slide in selected_slides[:limit]:
                page = str(int(slide.get("slideNo") or 0))
                page_facts = [item for item in facts if item["page"] == page]
                preview = " ; ".join(item["text"].rstrip(". ") for item in page_facts[:2])
                observations.append(
                    f"Page {page} — {preview}." if preview else f"Page {page} — aucun texte exploitable n'est disponible."
                )
        else:
            strengths = [sentence(item, "progrès") for item in facts if item["kind"] == "progress"][:2]
            observations = [sentence(item, "objectif") for item in facts if item["kind"] == "objective"][:2]
            risks = [sentence(item, "risque") for item in facts if item["kind"] == "risk"][:2]
            actions = [sentence(item, "prochaine étape") for item in facts if item["kind"] == "next_step"][:2]

        if focus == "specific_page" and not selected_slides:
            limits.append(f"La page {page_number} n'est pas disponible dans le Plan de saisie analysé.")
        if not any((strengths, observations, risks, actions, limits)):
            limits.append("Aucun texte exploitable ne correspond exactement à la rubrique demandée.")

        title_map = {
            "overview": f"Plan de saisie — {sub}",
            "specific_page": f"Analyse de la page {page_number}",
            "objectives": f"Objectifs — {sub}",
            "progress": f"Progrès — {sub}",
            "risks": f"Risques du plan — {sub}",
            "next_steps": f"Prochaines étapes — {sub}",
            "alignment": f"Objectifs et progrès — {sub}",
            "per_page": f"Synthèse page par page — {sub}",
        }
        found = len(strengths) + len(observations) + len(risks) + len(actions)
        summary = (
            f"{found} élément(s) correspondent à la demande dans {len(selected_slides)} page(s) analysée(s), sans ouvrir PowerPoint."
        )
        payload = {
            "title": title_map.get(focus, f"Plan de saisie — {sub}"),
            "summary": summary,
            "strengths": strengths[:2],
            "observations": observations[:limit],
            "risks": risks[:limit],
            "actions": actions[:2],
            "limits": limits[:2],
            "clarification": "",
            "confidence": "high" if found else "medium",
        }
        evidence: list[dict[str, str]] = []
        for category, items in (
            ("positive", strengths), ("neutral", observations),
            ("negative", risks), ("positive", actions), ("neutral", limits),
        ):
            for item in items:
                evidence.append({"label": "page", "classification": category, "sentence": item})
        return payload, evidence

    def _answer_plan_analysis(
        self,
        question: str,
        scope: tuple[str, dict[str, Any]] | None,
        history: Any = None,
    ) -> dict[str, Any]:
        if not scope:
            return {
                "intent": "plan_analysis",
                "answer": "Je peux analyser le contenu d'un Plan de saisie, mais le sous-projet doit être précisé.",
            }
        project, sub_data = scope
        sub = str(sub_data.get("name", ""))
        try:
            data = self.plan.extract_plan_content(project, sub, force=False)
        except Exception:
            data = {
                "exists": False,
                "message": "Le contenu du Plan de saisie ne peut pas être lu pour le moment.",
                "slides": [],
            }
        slides = list(data.get("slides", []) or [])
        if not slides:
            answer = str(data.get("message") or f"Aucun contenu de Plan de saisie analysable n'est disponible pour {sub}.")
            return {
                "intent": "plan_analysis", "answer": answer,
                "project": project, "sub": sub,
                "actions": [self._navigation_action(project, sub, "plan", "Afficher les pages analysées")],
            }

        profile = self._plan_question_profile(question)
        payload, selected_evidence = self._plan_structured_payload(slides, sub, profile)
        answer = format_structured_answer(payload) or str(payload.get("summary") or "")
        result = {
            "intent": "plan_analysis",
            "analysisFocus": profile.get("focus", "overview"),
            "answer": answer,
            "project": project,
            "sub": sub,
            "actions": [self._navigation_action(project, sub, "plan", "Afficher les pages analysées")],
        }

        safe_slides: list[dict[str, Any]] = []
        for slide in slides[:20]:
            sections: dict[str, list[str]] = {}
            for heading, values in (slide.get("sections", {}) or {}).items():
                sections[self._safe_context_text(heading, 120)] = [
                    self._safe_context_text(value, 500)
                    for value in list(values or [])[:12]
                    if self._safe_context_text(value, 500)
                ]
            safe_slides.append({
                "slide_number": slide.get("slideNo"),
                "sections": sections,
                "other_text": [
                    self._safe_context_text(value, 500)
                    for value in list(slide.get("other", []) or [])[:12]
                    if self._safe_context_text(value, 500)
                ],
            })
        image_paths: list[str] = []
        image_resolver = getattr(self.plan, "analysis_image_paths", None)
        if callable(image_resolver):
            try:
                image_paths = [str(path) for path in image_resolver(project, sub, max_images=4)]
            except Exception:
                image_paths = []
        ai_context: dict[str, Any] = {
            "context_type": "plan_analysis",
            "project": self._safe_context_text(project, 160),
            "subproject": self._safe_context_text(sub, 160),
            "source": "PPT Teams/OneDrive du sous-projet",
            "python_facts": {"page_count": len(slides), "visual_image_count": len(image_paths)},
            "question_profile": profile,
            "selected_evidence": selected_evidence,
            "response_contract": {
                "focus": profile.get("focus"),
                "max_items": profile.get("limit"),
                "forbidden": ["répondre avec toutes les rubriques si une seule est demandée", "réutiliser la réponse précédente"],
            },
            "slides": safe_slides,
        }
        if image_paths:
            ai_context["_private_plan_image_paths"] = image_paths
        return self._apply_ai_model(result, question, ai_context, history)

    def _answer_backups(self, scope: tuple[str, dict[str, Any]] | None) -> dict[str, Any]:
        if not scope:
            return {"intent": "backup", "answer": "Je peux rechercher les backups, mais le sous-projet doit être précisé."}
        project, sub_data = scope
        sub = str(sub_data.get("name", ""))
        try:
            data = self.backups.list_backups(project, sub, force=False, include_completeness=True)
        except Exception:
            data = {"source": [], "platform": [], "completeness": {}}
        items = [*data.get("source", []), *data.get("platform", [])]
        completeness = data.get("completeness", {}) or {}
        if not items:
            answer = f"Aucun backup trouvé pour {sub}."
        else:
            answer = f"{len(items)} backup(s) trouvé(s) pour {sub}."
            latest = str(completeness.get("lastBackup", ""))
            if latest:
                answer += f" Dernier dépôt : {latest}."
            status = str(completeness.get("statusLabel", ""))
            if status:
                answer += f" État : {status}."
            names = [str(item.get("name", "")) for item in items[:5] if item.get("name")]
            if names:
                answer += " Fichiers : " + ", ".join(names) + ("…" if len(items) > 5 else "")
        return {
            "intent": "backup",
            "answer": answer,
            "project": project,
            "sub": sub,
            "actions": [self._navigation_action(project, sub, "backup", "Afficher les Backup files")],
        }

    @staticmethod
    def _header_matches(question: str, headers: list[str]) -> list[str]:
        query_slug = slug(question)
        query_tokens = set(query_slug.split("_"))
        scored: list[tuple[float, int, str]] = []
        for header in headers:
            header_slug = slug(header)
            if not header_slug:
                continue
            header_tokens = {token for token in header_slug.split("_") if token not in {"act", "actual"}}
            if not header_tokens:
                continue
            overlap = len(header_tokens & query_tokens)
            score = overlap / len(header_tokens)
            if _contains_slug(query_slug, header_slug):
                score += 1.5
            if score >= 0.66 and overlap:
                scored.append((score, len(header_tokens), header))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        result: list[str] = []
        for _score, _length, header in scored:
            if header not in result:
                result.append(header)
        return result

    @staticmethod
    def _column_values(sub_data: dict[str, Any], header: str) -> list[float]:
        headers = list(sub_data.get("headers", []))
        if header not in headers:
            return []
        index = headers.index(header)
        values: list[float] = []
        for row in sub_data.get("rows", []):
            value = to_number(row[index] if index < len(row) else "")
            if value is not None and math.isfinite(value):
                values.append(value)
        return values

    @staticmethod
    def _arithmetic_from_question(question: str) -> tuple[str, float] | None:
        cleaned = question.casefold().replace("×", "*").replace("÷", "/").replace(",", ".")
        allowed = "0123456789.+-*/%() "
        chunks: list[str] = []
        current = ""
        for character in cleaned:
            if character in allowed:
                current += character
            elif current:
                chunks.append(current.strip())
                current = ""
        if current:
            chunks.append(current.strip())
        expressions = [chunk for chunk in chunks if any(op in chunk for op in "+-*/%") and any(c.isdigit() for c in chunk)]
        if not expressions:
            return None
        expression = max(expressions, key=len).strip()
        if not expression or len(expression) > 120:
            return None
        try:
            return expression, _safe_arithmetic(expression)
        except (SyntaxError, ValueError, ZeroDivisionError, OverflowError):
            return None

    @classmethod
    def _is_arithmetic_request(cls, question: str) -> bool:
        """Distingue un vrai calcul d'une date telle que 2026-07-20."""

        arithmetic = cls._arithmetic_from_question(question)
        if arithmetic is None:
            return False
        query_tokens = set(slug(question).split("_"))
        if query_tokens & _CALCULATION_WORDS:
            return True

        # Accepter aussi une expression seule (par exemple ``20 + 30``), avec
        # quelques mots neutres. Tout autre texte, notamment ``date
        # 2026-07-20``, ne doit pas déclencher le moteur de calcul.
        neutral_words = {
            "combien", "font", "fait", "resultat", "donne", "egal",
            "quelle", "est", "la", "le", "de", "du",
        }
        residue = "".join(
            " " if character in "0123456789.,+-*/%()=×÷" else character
            for character in question.casefold()
        )
        residue_tokens = {token for token in slug(residue).split("_") if token}
        return residue_tokens <= neutral_words

    def _answer_calculation(
        self, question: str, scope: tuple[str, dict[str, Any]] | None, updated: str
    ) -> dict[str, Any]:
        arithmetic = self._arithmetic_from_question(question)
        if arithmetic and not scope:
            expression, result = arithmetic
            return {
                "intent": "calculation",
                "answer": f"Résultat : {expression} = {_format_number(result)}.",
            }
        if not scope:
            return {"intent": "calculation", "answer": "Je peux calculer les KPI, mais le sous-projet doit être précisé."}
        project, sub_data = scope
        sub = str(sub_data.get("name", ""))
        headers = list(sub_data.get("headers", []))
        matched = self._header_matches(question, headers)
        numeric_matches = [header for header in matched if self._column_values(sub_data, header)]
        query_tokens = set(slug(question).split("_"))

        compare = bool(query_tokens & {"ecart", "difference", "variation", "compare", "comparaison", "versus", "vs"})
        needs_clarification = False
        if compare:
            if len(numeric_matches) >= 2:
                first, second = numeric_matches[:2]
                first_total = sum(self._column_values(sub_data, first))
                second_total = sum(self._column_values(sub_data, second))
                difference = first_total - second_total
                answer = (
                    f"Pour {sub}, total {first} = {_format_number(first_total)} ; "
                    f"total {second} = {_format_number(second_total)} ; "
                    f"écart ({first} − {second}) = {_format_number(difference)}"
                )
                if abs(second_total) > 1e-12:
                    answer += f", soit {_format_number(100 * difference / abs(second_total))} %."
                else:
                    answer += ". Le pourcentage n’est pas calculable car la seconde valeur vaut zéro."
            else:
                available = [header for header in headers if self._column_values(sub_data, header)]
                recognized = ", ".join(numeric_matches) if numeric_matches else "aucune"
                preview = ", ".join(available[:8])
                needs_clarification = True
                if len(numeric_matches) == 1:
                    answer = (
                        f"Écart non calculé pour {sub}. J’ai reconnu « {recognized} » : "
                        "quelle seconde colonne faut-il comparer ?"
                    )
                else:
                    answer = (
                        f"Écart non calculé pour {sub}. Entre quelles deux colonnes "
                        "voulez-vous calculer l’écart ?"
                    )
                if "forecast" in query_tokens and not any(
                    "forecast" in slug(header).split("_") for header in numeric_matches
                ):
                    answer += " La colonne demandée « Forecast » est absente ou ne contient aucune valeur numérique."
                if preview:
                    answer += f" Choix disponibles : {preview}."
        elif numeric_matches:
            header = numeric_matches[0]
            values = self._column_values(sub_data, header)
            if "moyenne" in query_tokens:
                value, label = sum(values) / len(values), "moyenne"
            elif "minimum" in query_tokens or "min" in query_tokens:
                value, label = min(values), "minimum"
            elif "maximum" in query_tokens or "max" in query_tokens:
                value, label = max(values), "maximum"
            elif "combien" in query_tokens or "nombre" in query_tokens:
                value, label = float(len(values)), "nombre de valeurs renseignées"
            else:
                value, label = sum(values), "total"
            answer = f"Pour {sub}, {label} de {header} = {_format_number(value)} ({len(values)} valeur(s) numérique(s))."
        elif arithmetic:
            expression, result = arithmetic
            answer = f"Résultat : {expression} = {_format_number(result)}."
        else:
            available = [header for header in headers if self._column_values(sub_data, header)]
            preview = ", ".join(available[:8])
            answer = (
                "Je n’ai pas identifié la colonne à calculer. Indiquez son nom exact"
                + (f", par exemple : {preview}." if preview else ".")
            )
        if updated:
            answer += f" Source Excel mise à jour le {updated}."
        result = {
            "intent": "calculation",
            "answer": answer,
            "project": project,
            "sub": sub,
            "actions": [self._navigation_action(project, sub, "kpi", "Ouvrir le tableau KPI")],
        }
        if needs_clarification:
            result["needsClarification"] = True
        return result

    def _answer_analysis(
        self,
        question: str,
        scope: tuple[str, dict[str, Any]] | None,
        updated: str,
        history: Any = None,
        focus_hint: str = "",
        limit_hint: int = 0,
    ) -> dict[str, Any]:
        if not scope:
            return {
                "intent": "analysis",
                "answer": "Je peux analyser les KPI, mais le sous-projet doit être précisé.",
            }
        project, sub_data = scope
        sub = str(sub_data.get("name", ""))
        context = self._scope_llm_context(scope, updated, context_type="kpi_analysis")
        payload, profile = self._question_specific_kpi_payload(
            question,
            context,
            sub,
            updated,
            focus_hint=focus_hint,
            limit_hint=limit_hint,
        )
        answer = format_structured_answer(payload) or str(payload.get("summary") or "")
        result = {
            "intent": "analysis",
            "analysisFocus": profile.get("focus", "overview"),
            "answer": answer,
            "project": project,
            "sub": sub,
            "actions": [self._navigation_action(project, sub, "kpi", "Voir les KPI analysés")],
        }
        return self._apply_ai_model(result, question, context, history)

    def _faq_answer(self, question: str) -> dict[str, Any] | None:
        query = slug(question)
        query_tokens = set(query.split("_"))
        best: tuple[float, dict[str, Any]] | None = None
        for entry in self._load_knowledge():
            for example in entry.get("questions", []):
                normalized = slug(example)
                example_tokens = set(normalized.split("_"))
                union = query_tokens | example_tokens
                jaccard = len(query_tokens & example_tokens) / len(union) if union else 0.0
                sequence = SequenceMatcher(None, query, normalized).ratio()
                score = 0.65 * jaccard + 0.35 * sequence
                if normalized and (_contains_slug(query, normalized) or _contains_slug(normalized, query)):
                    score += 0.15
                if best is None or score > best[0]:
                    best = (score, entry)
        if best and best[0] >= 0.42:
            return {
                "intent": "knowledge",
                "knowledgeId": best[1].get("id", "faq"),
                "answer": best[1]["answer"],
            }
        return None

    @staticmethod
    def _help_answer(data: dict[str, Any]) -> dict[str, Any]:
        scope_count = len(AIService._visible_scopes(data))
        return {
            "intent": "help",
            "answer": (
                "Je peux analyser vos KPI, calculer un total, une moyenne ou un écart, "
                "retrouver un Plan de saisie et vérifier les backups. "
                f"Je travaille uniquement sur vos {scope_count} sous-projet(s) autorisé(s). "
                "Exemples : « Analyse Morocco », « Écart 2026 Forecast vs 2026 Plan pour Germany », "
                "« Donne-moi le Plan de saisie BENELUX » ou « Quels backups pour Troyes ? »."
            ),
        }

    # ================================================================== #
    # ROUTAGE PAR PLAN : le modele propose, Python valide et execute.
    # Reutilise les methodes deterministes existantes. Repli transparent
    # sur le routeur par mots-cles si pas de modele / plan invalide.
    # ================================================================== #
    def _catalog(
        self,
        visible_data: dict[str, Any],
        current_scope: tuple[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Ce que le modele a le DROIT de citer (scopes/colonnes autorises)."""
        scopes = self._visible_scopes(visible_data)
        names = [str(scope.get("name", "")) for _p, scope in scopes if scope.get("name")]
        headers = {
            str(scope.get("name", "")): [str(h) for h in scope.get("headers", []) if str(h)][:40]
            for _p, scope in scopes
        }
        current_name = ""
        if current_scope:
            current_name = str(current_scope[1].get("name", "")).strip()
            if current_name not in names:
                current_name = ""
        return {
            "scopes": names,
            "headers": headers,
            "current_scope": current_name,
        }

    def _match_scope_by_name(
        self, name: str, visible_data: dict[str, Any]
    ) -> tuple[str, dict[str, Any]] | None:
        want = slug(name)
        if not want:
            return None
        for project_label, scope in self._visible_scopes(visible_data):
            for alias in self._scope_aliases(str(scope.get("name", ""))):
                if want == alias or _contains_slug(want, alias) or _contains_slug(alias, want):
                    return (project_label, scope)
        return None

    @staticmethod
    def _match_one_header(name: str, headers: list[str]) -> str | None:
        want = slug(name)
        if not want:
            return None
        best, best_score = None, 0.0
        for header in headers:
            header_slug = slug(header)
            if header_slug == want:
                return header
            want_tokens, header_tokens = set(want.split("_")), set(header_slug.split("_"))
            if not header_tokens:
                continue
            overlap = len(want_tokens & header_tokens)
            score = overlap / len(header_tokens) + (0.5 if _contains_slug(want, header_slug) else 0.0)
            if overlap and score > best_score:
                best, best_score = header, score
        return best if best_score >= 0.6 else None

    def _validate_plan(
        self, raw: Any, visible_data: dict[str, Any]
    ) -> dict[str, Any] | None:
        if not isinstance(raw, dict):
            return None
        allowed_intents = {
            "calculation", "analysis", "plan", "plan_analysis", "backup", "knowledge", "help",
        }
        allowed_ops = {"sum", "average", "min", "max", "count", "gap", "rank"}
        intent = str(raw.get("intent", "")).strip().lower()
        intent = intent if intent in allowed_intents else ""
        operation = str(raw.get("operation", "")).strip().lower()
        operation = operation if operation in allowed_ops else ""
        resolved: list[tuple[str, dict[str, Any]]] = []
        unknown: list[str] = []
        for name in (raw.get("scopes") or []):
            match = self._match_scope_by_name(str(name), visible_data)
            (resolved.append(match) if match else unknown.append(str(name)))
        headers = list(resolved[0][1].get("headers", [])) if resolved else []
        columns: list[str] = []
        for candidate in (raw.get("columns") or []):
            header = self._match_one_header(str(candidate), headers)
            if header and header not in columns:
                columns.append(header)
        return {
            "intent": intent,
            "scopes": resolved,
            "unknown_scopes": unknown,
            "operation": operation,
            "columns": columns,
            "focus": str(raw.get("focus", "")).strip().casefold(),
            "limit": max(1, min(6, int(raw.get("limit", 3) or 3)))
            if str(raw.get("limit", 3)).strip().isdigit() else 3,
            "clarify": str(raw.get("clarify", "")).strip(),
        }

    def _answer_ranking(self, visible_data: dict[str, Any]) -> dict[str, Any]:
        scopes = self._visible_scopes(visible_data)
        ranked = sorted(
            (
                (str(scope.get("name", "")), int((scope.get("kpi", {}) or {}).get("fillRate", 0) or 0))
                for _p, scope in scopes
            ),
            key=lambda item: item[1],
        )
        if not ranked:
            return {"intent": "analysis", "answer": "Aucun sous-projet a classer."}
        worst = " ; ".join(f"{name} ({rate} %)" for name, rate in ranked[:3])
        best = " ; ".join(f"{name} ({rate} %)" for name, rate in ranked[::-1][:3])
        return {
            "intent": "ranking",
            "answer": (
                f"Classement par taux de remplissage — plus faibles : {worst}. "
                f"Plus complets : {best}."
            ),
        }

    def _answer_comparison(self, plan: dict[str, Any], updated: str) -> dict[str, Any]:
        column = plan["columns"][0]
        parts: list[str] = []
        for _project_label, scope in plan["scopes"]:
            values = self._column_values(scope, column)
            total = sum(values) if values else 0.0
            parts.append(f"{scope.get('name')} : {_format_number(total)}")
        answer = f"Comparaison de « {column} » — " + " ; ".join(parts) + "."
        if updated:
            answer += f" Source Excel mise a jour le {updated}."
        return {"intent": "comparison", "answer": answer}

    def _dispatch_plan(
        self, plan: dict[str, Any], question: str, updated: str, history: Any
    ) -> dict[str, Any] | None:
        if plan is None or not plan.get("intent"):
            return None
        if plan["unknown_scopes"] and not plan["scopes"]:
            return {
                "ok": True,
                "intent": "access_denied",
                "answer": (
                    "Je ne trouve pas ce sous-projet dans vos acces : "
                    f"{', '.join(plan['unknown_scopes'])}."
                ),
            }
        if len(plan["scopes"]) >= 2 and plan["columns"]:
            return self._answer_comparison(plan, updated)
        scope = plan["scopes"][0] if plan["scopes"] else None
        if plan["intent"] == "analysis" and scope and str(plan.get("focus") or ""):
            return self._answer_analysis(
                question,
                scope,
                updated,
                history,
                focus_hint=str(plan.get("focus") or ""),
                limit_hint=int(plan.get("limit") or 3),
            )
        if plan["operation"] == "gap":
            columns = plan["columns"]
            # L'operation du PLAN fait autorite : on ne passe que les
            # colonnes validees, sans la question brute qui contaminerait
            # la detection (ex. « combien » forcerait un comptage).
            enriched = (
                f"ecart {columns[0]} vs {columns[1]}"
                if len(columns) >= 2
                else f"ecart {' '.join(columns)} {question}".strip()
            )
            return self._answer_calculation(enriched, scope, updated)
        if plan["operation"] in {"sum", "average", "min", "max", "count"} and plan["columns"]:
            hint = {
                "sum": "total", "average": "moyenne", "min": "minimum",
                "max": "maximum", "count": "combien",
            }[plan["operation"]]
            # Operation du PLAN autoritaire : seule la colonne validee est
            # transmise, la question brute est ecartee pour ne pas fausser.
            return self._answer_calculation(f"{hint} {plan['columns'][0]}", scope, updated)
        if plan["intent"] == "plan_analysis":
            return self._answer_plan_analysis(question, scope, history)
        if plan["intent"] == "plan":
            return self._answer_plan(scope)
        if plan["intent"] == "backup":
            return self._answer_backups(scope)
        if plan["intent"] in {"analysis", "calculation"} and scope:
            return self._answer_analysis(
                question,
                scope,
                updated,
                history,
                focus_hint=str(plan.get("focus") or ""),
                limit_hint=int(plan.get("limit") or 3),
            )
        return None

    def _answer_with_planner(
        self,
        user: dict[str, Any],
        question: str,
        visible_data: dict[str, Any],
        updated: str,
        history: Any,
        current_scope: tuple[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        if self.ai_model is None:
            return None
        try:
            raw = self.ai_model.plan_request(
                question,
                self._catalog(visible_data, current_scope=current_scope),
                history=history,
            )
        except Exception:
            return None
        plan = self._validate_plan(raw, visible_data)
        if plan is None or not plan.get("intent"):
            return None
        if plan["operation"] == "rank":
            question_slug = slug(question)
            cross_scope_request = (
                "sous_projet" in question_slug
                or "sous_projets" in question_slug
                or len(plan.get("scopes") or []) >= 2
            )
            if cross_scope_request:
                return self._answer_ranking(visible_data)
            ranked_scope = plan["scopes"][0] if plan.get("scopes") else current_scope
            if ranked_scope is not None:
                return self._answer_analysis(
                    question,
                    ranked_scope,
                    updated,
                    history,
                    focus_hint="top_gaps",
                    limit_hint=int(plan.get("limit") or 3),
                )
            return self._answer_ranking(visible_data)
        return self._dispatch_plan(plan, question, updated, history)

    def answer(
        self,
        user: dict[str, Any],
        question: str,
        project: str = "",
        sub: str = "",
        history: Any = None,
    ) -> dict[str, Any]:
        question = str(question or "").strip()
        if not question:
            raise ValueError("Écrivez une question.")
        if len(question) > MAX_QUESTION_CHARS:
            raise ValueError(f"Question trop longue ({MAX_QUESTION_CHARS} caractères maximum).")
        if not self._allow_request(user):
            raise ValueError("Trop de questions en une minute. Attendez quelques instants.")

        raw_data = self.excel.load(force=False)
        visible_data = self.auth.filter_data(user, raw_data)
        if not visible_data.get("ok"):
            return {
                "ok": True,
                "intent": "data_unavailable",
                "answer": "Les données Excel ne sont pas disponibles pour le moment. Utilisez « Actualiser maintenant » puis réessayez.",
            }

        scope, explicit_denied = self._resolve_scope(question, visible_data, project, sub)
        if explicit_denied:
            return {
                "ok": True,
                "intent": "access_denied",
                "answer": "Je ne trouve pas ce sous-projet dans vos accès. L’assistant applique les mêmes autorisations que la plateforme.",
            }

        query_slug = slug(question)
        tokens = set(query_slug.split("_"))
        updated = str(visible_data.get("updated", ""))
        plan_content_tokens = {
            "page", "pages", "slide", "slides", "objectif", "objectifs",
            "objective", "objectives", "accomplissement", "accomplissements",
            "progres", "progression", "goals", "periode",
        }
        obvious_plan_analysis = (
            ("plan" in tokens and bool(tokens & (plan_content_tokens | {"risque", "risques", "issue", "issues"})))
            or (bool(tokens & {"page", "pages", "slide", "slides"}) and bool(tokens & _ANALYSIS_WORDS))
            or (
                bool(tokens & {"objectif", "objectifs", "objective", "objectives"})
                and bool(tokens & {"progres", "progression", "accomplissement", "accomplissements"})
            )
        )

        # Le routeur Python est prioritaire dès que l'intention est explicite.
        # Cela évite un appel Qwen inutile avant chaque analyse/calcul et réduit
        # fortement la latence sur CPU. Le planner local reste réservé aux demandes
        # réellement ambiguës.
        clear_local_intent = (
            obvious_plan_analysis
            or bool(tokens & (_ANALYSIS_WORDS | _BACKUP_WORDS))
            or query_slug in {"bonjour", "salut", "hello", "aide", "help", "que_peux_tu_faire"}
            or any(_contains_slug(query_slug, phrase) for phrase in _PLAN_PHRASES)
        )
        planned = None
        if not clear_local_intent:
            planned = self._answer_with_planner(
                user,
                question,
                visible_data,
                updated,
                history,
                current_scope=scope,
            )
        if planned is not None:
            planned.setdefault("ok", True)
            planned.setdefault("mode", "python-secure")
            planned["dataRevision"] = str(visible_data.get("contentRevision", ""))
            return planned
        is_plan = obvious_plan_analysis or any(_contains_slug(query_slug, phrase) for phrase in _PLAN_PHRASES) or (
            "plan" in tokens and "saisie" in tokens
        )
        is_plan_analysis = obvious_plan_analysis or (is_plan and bool(tokens & _ANALYSIS_WORDS))
        comparison_follow_up = False
        if scope and self._history_waits_for_comparison(history):
            follow_up_matches = self._header_matches(
                question, list(scope[1].get("headers", []))
            )
            comparison_follow_up = len(follow_up_matches) >= 2
        explicit_calculation_tokens = {
            "calcul", "calcule", "calculer", "combien", "total", "somme",
            "moyenne", "minimum", "maximum", "difference", "versus", "vs",
        }
        is_kpi_analysis_question = (
            bool(tokens & {"kpi", "indicateur", "indicateurs"})
            and not bool(tokens & explicit_calculation_tokens)
        )
        if is_plan_analysis:
            result = self._answer_plan_analysis(question, scope, history)
        elif is_plan:
            result = self._answer_plan(scope)
        elif tokens & _BACKUP_WORDS:
            result = self._answer_backups(scope)
        elif is_kpi_analysis_question:
            result = self._answer_analysis(question, scope, updated, history)
        elif tokens & _CALCULATION_WORDS or self._is_arithmetic_request(question) or comparison_follow_up:
            calculation_question = f"écart {question}" if comparison_follow_up else question
            result = self._answer_calculation(calculation_question, scope, updated)
        elif tokens & _ANALYSIS_WORDS:
            result = self._answer_analysis(question, scope, updated, history)
        elif query_slug in {"bonjour", "salut", "hello", "aide", "help", "que_peux_tu_faire"}:
            result = self._help_answer(visible_data)
        else:
            result = self._faq_answer(question)
            if result is not None:
                result = self._apply_ai_model(
                    result,
                    question,
                    {
                        "context_type": "validated_knowledge",
                        "python_facts": {"validated_answer": result["answer"]},
                    },
                    history,
                )
            elif scope:
                result = self._answer_analysis(question, scope, updated, history)
            else:
                generated = None
                if self.ai_model is not None:
                    try:
                        generated = self.ai_model.answer(
                            question,
                            self._scope_llm_context(scope, updated) if scope
                            else {"context_type": "path_forward_knowledge"},
                            self._load_knowledge(),
                            history=history,
                        )
                    except Exception:
                        generated = None
                if generated:
                    result = {
                        "intent": "knowledge",
                        "answer": str(generated.get("answer", "")),
                        "mode": str(generated.get("mode") or "cloud-api"),
                        "model": str(generated.get("model") or ""),
                    }
                else:
                    result = self._help_answer(visible_data)
                    result["answer"] = (
                        "Je n’ai pas trouvé de réponse certaine dans la base Path Forward. "
                        "Vous pouvez reformuler ou ajouter cette question à la base Q/R administrateur. "
                        + result["answer"]
                    )

        result.setdefault("ok", True)
        result.setdefault("mode", "python-secure")
        result["dataRevision"] = str(visible_data.get("contentRevision", ""))
        return result
