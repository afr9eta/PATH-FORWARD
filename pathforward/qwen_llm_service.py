from __future__ import annotations

"""Service Qwen local pour Path Forward, sans clé API ni service distant.

Le modèle GGUF est servi uniquement sur l'interface loopback par llama.cpp.
Les calculs, droits, preuves et validations restent gérés par Python.
"""

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .ai_prompts import (
    ANSWER_SCHEMA,
    PLANNER_SCHEMA,
    answer_system_prompt,
    format_structured_answer,
    planner_system_prompt,
)
from .knowledge_service import KnowledgeService
from .qwen_runtime import qwen_status, start_qwen_background, start_qwen_runtime


DEFAULT_MODEL_PATH = "models/Qwen3-0.6B-Q8_0.gguf"
DEFAULT_MODEL_NAME = "Qwen3-0.6B-Q8_0"
DEFAULT_BASE_URL = "http://127.0.0.1:11435"


def _local_url(value: str) -> bool:
    parsed = urlparse(str(value or "").strip())
    return parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}


class LocalAIError(RuntimeError):
    """Erreur locale nettoyée pour ne pas exposer de chemin ou de détail sensible."""

    def __init__(self, message: str, status: int | None = None, detail: str = ""):
        self.status = status
        self.detail = _clean_error_detail(detail)
        suffix = f" Détail local : {self.detail}" if self.detail else ""
        super().__init__(f"{message}{suffix}")


def _flag(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().casefold() in {"1", "true", "yes", "oui", "on"}


def _number(value: Any, low: float, high: float, default: float) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, result))


def _clean_error_detail(value: Any) -> str:
    text = " ".join(str(value or "").replace("\x00", " ").split())
    text = re.sub(r"(?:[A-Za-z]:\\|/)[^\s\"']+", "[CHEMIN_MASQUE]", text)
    return text[:700]


class QwenLocalLLMService(KnowledgeService):
    """Même contrat que l'ancien service IA, mais exécuté entièrement en local."""

    def __init__(self, settings):
        super().__init__(settings)
        raw = settings.raw.get("local_ai", {}) if isinstance(settings.raw, dict) else {}
        raw = raw if isinstance(raw, dict) else {}

        self.enabled = _flag(raw.get("enabled"), default=True)
        self.auto_start = _flag(raw.get("auto_start"), default=True)
        self.model_path = str(
            os.environ.get("PF_QWEN_MODEL")
            or raw.get("model_path")
            or raw.get("model")
            or DEFAULT_MODEL_PATH
        ).strip()
        self.model = str(raw.get("model_name") or DEFAULT_MODEL_NAME).strip()[:120]
        self.request_model = str(raw.get("request_model") or self.model_path).strip()
        self.base_url = str(os.environ.get("PF_QWEN_URL") or raw.get("base_url") or DEFAULT_BASE_URL).strip()
        self.executable = str(
            os.environ.get("PF_LLAMA_SERVER")
            or raw.get("llama_server_executable")
            or "llama-server"
        ).strip()
        self.timeout_seconds = _number(raw.get("timeout_seconds"), 5, 180, 25)
        self.temperature = _number(raw.get("temperature"), 0, 0.5, 0.1)
        self.max_context_chars = int(_number(raw.get("max_context_chars"), 2_000, 24_000, 6_500))
        self.max_answer_chars = int(_number(raw.get("max_answer_chars"), 500, 8_000, 3_200))
        self.context_size = int(_number(raw.get("context_size"), 1_024, 32_768, 4_096))
        self.cpu_threads = int(_number(raw.get("cpu_threads"), 0, 128, 0))
        self.max_predict_tokens = int(_number(raw.get("max_predict_tokens"), 128, 2_048, 420))
        self.last_error = ""
        self.last_response_mode = ""
        self.send_plan_preview_images = False
        self.max_plan_images = 0
        self.max_plan_image_bytes = 0

    def status(self, force: bool = False) -> dict[str, Any]:
        if not self.enabled:
            return {
                "enabled": False,
                "available": False,
                "mode": "python-secure",
                "model": self.model,
                "message": "Qwen local désactivé ; calculs Python actifs.",
            }
        if not _local_url(self.base_url):
            return {
                "enabled": True,
                "available": False,
                "mode": "python-secure",
                "model": self.model,
                "message": "Adresse Qwen refusée : seule une adresse locale est autorisée.",
            }
        state = qwen_status(
            self.model_path,
            self.base_url,
            executable=self.executable,
            timeout=2.5 if force else 0.8,
        )
        if state.get("available"):
            return {
                "enabled": True,
                "available": True,
                "mode": "local-qwen",
                "model": self.model,
                "message": "Assistant Qwen local actif, sans clé API.",
            }
        if state.get("starting"):
            message = "Qwen local est en cours de démarrage."
        elif not state.get("installed", True):
            message = "llama.cpp est introuvable sur le serveur."
        elif not state.get("model_installed", True):
            message = "Le fichier Qwen3-0.6B-Q8_0.gguf est introuvable dans models."
        else:
            message = str(state.get("error") or "Qwen local n'est pas encore prêt.")
        return {
            "enabled": True,
            "available": False,
            "mode": "python-secure",
            "model": self.model,
            "message": message,
        }

    def start_runtime(self, *, background: bool = True, wait_seconds: float = 0.0):
        kwargs = {
            "model": self.model_path,
            "base_url": self.base_url,
            "executable": self.executable,
            "context_size": self.context_size,
            "threads": self.cpu_threads,
            "max_predict_tokens": self.max_predict_tokens,
        }
        if background:
            return start_qwen_background(**kwargs)
        return start_qwen_runtime(**kwargs, wait_seconds=wait_seconds)

    def _request_api(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not _local_url(self.base_url):
            raise LocalAIError("Adresse du moteur local invalide.")
        request = urllib.request.Request(
            self.base_url.rstrip("/") + "/v1/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=float(self.timeout_seconds)) as response:
                body = response.read(5_000_000).decode("utf-8", errors="replace")
                parsed = json.loads(body or "{}")
            if not isinstance(parsed, dict):
                raise LocalAIError("Réponse Qwen locale invalide.")
            return parsed
        except urllib.error.HTTPError as exc:
            detail = exc.read(2_000).decode("utf-8", errors="replace") if exc.fp else str(exc)
            raise LocalAIError(
                f"Le moteur Qwen local a refusé la requête (HTTP {exc.code}).",
                exc.code,
                detail,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
            raise LocalAIError("Connexion au moteur Qwen local impossible.", detail=str(exc)) from exc

    @staticmethod
    def _response_text(response: dict[str, Any]) -> str:
        choices = response.get("choices", [])
        if not isinstance(choices, list) or not choices:
            raise LocalAIError("Qwen local n\'a retourné aucun choix de réponse.")
        first = choices[0] if isinstance(choices[0], dict) else {}
        message = first.get("message", {}) if isinstance(first, dict) else {}
        content = message.get("content", "") if isinstance(message, dict) else ""
        if isinstance(content, str) and content.strip():
            return content.strip()
        if isinstance(content, list):
            text = "".join(
                str(item.get("text", ""))
                for item in content
                if isinstance(item, dict)
            ).strip()
            if text:
                return text
        raise LocalAIError("Qwen local a retourné une réponse vide.")

    def _base_payload(
        self,
        messages: list[dict[str, str]],
        max_tokens: int,
        temperature: float,
    ) -> dict[str, Any]:
        return {
            "model": self.request_model,
            "messages": messages,
            "stream": False,
            "temperature": temperature,
            "max_tokens": min(max_tokens, self.max_predict_tokens),
        }

    def _generate(
        self,
        system: str,
        user: str,
        schema: dict[str, Any],
        history: Any,
        max_tokens: int,
        temperature: float,
        extra_parts: list[dict[str, Any]] | None = None,
    ) -> str:
        del schema, extra_parts
        self.last_error = ""
        self.last_response_mode = ""
        messages: list[dict[str, str]] = [
            {"role": "system", "content": "/no_think\n" + system}
        ]
        for item in self._safe_history(history):
            role = "assistant" if item["role"] == "assistant" else "user"
            messages.append({"role": role, "content": item["content"]})
        messages.append({"role": "user", "content": user})

        base = self._base_payload(messages, max_tokens, temperature)
        attempts = [
            ("json_object", {"type": "json_object"}),
            ("plain_json", None),
        ]
        errors: list[str] = []
        for mode, response_format in attempts:
            payload = dict(base)
            if response_format is not None:
                payload["response_format"] = response_format
            try:
                response = self._request_api(payload)
                text = self._response_text(response)
                result = self._extract_json_text(text)
                self.last_response_mode = mode
                return result
            except Exception as exc:
                errors.append(f"{mode}: {_clean_error_detail(exc)}")
        self.last_error = " | ".join(errors)[:1800] or "Échec Qwen local non précisé."
        raise LocalAIError("Qwen local n'a pas retourné un JSON exploitable.", detail=self.last_error)

    @staticmethod
    def _extract_json_text(text: str) -> str:
        value = str(text or "").strip()
        value = re.sub(r"<think>.*?</think>", "", value, flags=re.I | re.S).strip()
        if value.startswith("```"):
            value = re.sub(r"^```(?:json)?\s*", "", value, flags=re.I)
            value = re.sub(r"\s*```$", "", value)
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return value
        except Exception:
            pass
        start = value.find("{")
        end = value.rfind("}")
        if start >= 0 and end > start:
            candidate = value[start:end + 1]
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return candidate
        raise LocalAIError("Qwen local n'a pas retourné un objet JSON exploitable.")

    @staticmethod
    def _public_context(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                str(key): QwenLocalLLMService._public_context(item)
                for key, item in value.items()
                if not str(key).startswith("_private_")
            }
        if isinstance(value, (list, tuple)):
            return [QwenLocalLLMService._public_context(item) for item in value]
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        return str(value)

    @staticmethod
    def _context_dump(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)

    def _bounded_context_json(self, context: dict[str, Any]) -> str:
        safe = self._public_context(context)
        if not isinstance(safe, dict):
            safe = {}
        encoded = self._context_dump(safe)
        if len(encoded) <= self.max_context_chars:
            return encoded

        compact = dict(safe)
        if isinstance(compact.get("kpi_rows"), list):
            compact["kpi_rows"] = compact["kpi_rows"][:20]
        if isinstance(compact.get("row_diagnostics"), list):
            compact["row_diagnostics"] = compact["row_diagnostics"][:24]
        if isinstance(compact.get("slides"), list):
            compact["slides"] = compact["slides"][:8]
        encoded = self._context_dump(compact)
        if len(encoded) <= self.max_context_chars:
            return encoded

        compact.pop("kpi_rows", None)
        if isinstance(compact.get("row_diagnostics"), list):
            compact["row_diagnostics"] = compact["row_diagnostics"][:14]
        if isinstance(compact.get("slides"), list):
            compact["slides"] = compact["slides"][:5]
        compact["context_truncated"] = True
        encoded = self._context_dump(compact)
        if len(encoded) <= self.max_context_chars:
            return encoded

        minimal: dict[str, Any] = {
            key: compact[key]
            for key in (
                "context_type", "project", "subproject", "source",
                "last_excel_update", "python_facts", "question_profile",
                "selected_evidence", "response_contract", "vision_images_supplied",
            )
            if key in compact
        }
        if isinstance(compact.get("row_diagnostics"), list):
            minimal["row_diagnostics"] = compact["row_diagnostics"][:6]
        if isinstance(compact.get("slides"), list):
            minimal["slides"] = compact["slides"][:3]
        minimal["context_truncated"] = True
        encoded = self._context_dump(minimal)
        if len(encoded) <= self.max_context_chars:
            return encoded

        minimal.pop("row_diagnostics", None)
        minimal.pop("slides", None)
        facts = minimal.get("python_facts")
        if isinstance(facts, dict):
            facts = dict(facts)
            facts.pop("column_statistics", None)
            minimal["python_facts"] = facts
        encoded = self._context_dump(minimal)
        if len(encoded) <= self.max_context_chars:
            return encoded

        return self._context_dump({
            "context_type": str(safe.get("context_type", ""))[:80],
            "project": str(safe.get("project", ""))[:160],
            "subproject": str(safe.get("subproject", ""))[:160],
            "context_truncated": True,
        })

    def connection_diagnostic(self) -> dict[str, Any]:
        status = self.status(force=True)
        result = {
            "enabled": bool(status.get("enabled")),
            "available": bool(status.get("available")),
            "model": self.model,
            "base_url": self.base_url,
            "structured_output": False,
            "response_mode": "",
            "error": "",
        }
        if not status.get("available"):
            result["error"] = str(status.get("message") or "Qwen local indisponible.")
            return result
        try:
            content = self._generate(
                "Retourne uniquement un objet JSON avec status égal à ok.",
                "Test technique Path Forward.",
                {"type": "object"},
                [],
                120,
                0,
            )
            parsed = json.loads(content)
            result["structured_output"] = isinstance(parsed, dict) and bool(parsed.get("status"))
            result["response_mode"] = self.last_response_mode
        except Exception as exc:
            self.last_error = _clean_error_detail(exc)
            result["error"] = self.last_error
        return result

    def plan_request(
        self, question: str, catalog: dict[str, Any], history: Any = None
    ) -> dict[str, Any] | None:
        self.last_error = ""
        if not self.status().get("available"):
            return None
        user = (
            f"QUESTION : {question}\n\n"
            f"CURRENT_SCOPE : {catalog.get('current_scope') or 'AUCUN'}\n"
            "SCOPES AUTORISES : "
            f"{json.dumps(catalog.get('scopes', []), ensure_ascii=False)}\n"
            "COLONNES PAR SCOPE : "
            f"{json.dumps(catalog.get('headers', {}), ensure_ascii=False)[:4_000]}"
        )
        try:
            content = self._generate(
                planner_system_prompt(), user, PLANNER_SCHEMA, history, 420, 0
            )
            result = json.loads(content)
            if not isinstance(result, dict):
                raise ValueError("Le planner local n'a pas retourné un objet.")
            if not isinstance(result.get("scopes"), list) or not isinstance(result.get("columns"), list):
                raise ValueError("Le planner local ne respecte pas le contrat attendu.")
            return result
        except Exception as exc:
            self.last_error = _clean_error_detail(exc)
            return None

    def answer(
        self,
        question: str,
        context: dict[str, Any] | None,
        faq_entries: list[dict[str, Any]],
        history: Any = None,
    ) -> dict[str, str] | None:
        self.last_error = ""
        status = self.status()
        if not status.get("available"):
            self.last_error = str(status.get("message") or "Qwen local indisponible.")
            return None
        context = context if isinstance(context, dict) else {}
        knowledge = self.retrieve(question, faq_entries)
        if not context and not knowledge:
            self.last_error = "Aucun contexte ni extrait Knowledge à analyser."
            return None

        prompt_context = dict(context)
        profile = prompt_context.get("question_profile", {}) or {}
        focus = str(profile.get("focus") or "overview")
        if str(prompt_context.get("context_type") or "") == "kpi_analysis" and focus != "overview":
            prompt_context = {
                "context_type": "kpi_analysis",
                "project": prompt_context.get("project", ""),
                "subproject": prompt_context.get("subproject", ""),
                "last_excel_update": prompt_context.get("last_excel_update", ""),
                "question_profile": profile,
                "selected_evidence": prompt_context.get("selected_evidence", []),
                "response_contract": prompt_context.get("response_contract", {}),
            }
        context_json = self._bounded_context_json(prompt_context)
        knowledge_text = "\n\n".join(
            f"[{item['source']}]\n{item['text']}" for item in knowledge
        )[:4_000]
        user = (
            f"QUESTION UTILISATEUR : {question}\n\n"
            f"<DATA_FACTS>\n{context_json}\n</DATA_FACTS>\n\n"
            f"<DATA_KNOWLEDGE>\n{knowledge_text or 'Aucun extrait pertinent.'}\n"
            "</DATA_KNOWLEDGE>"
        )
        try:
            content = self._generate(
                answer_system_prompt(str(context.get("context_type") or "")),
                user,
                ANSWER_SCHEMA,
                history,
                420,
                min(self.temperature, 0.10),
            )
            parsed = json.loads(content)
            rendered = format_structured_answer(parsed)
            if not rendered:
                raise ValueError("Le JSON local est vide après validation.")
            return {
                "answer": rendered[: self.max_answer_chars],
                "model": self.model,
                "mode": "local-qwen",
            }
        except Exception as exc:
            self.last_error = _clean_error_detail(exc)
            return None

    def startup_summary(self) -> str:
        status = self.status()
        if status.get("available"):
            return f"Qwen local actif, modèle={self.model}, aucune clé API"
        return str(status.get("message") or "fallback Python")


__all__ = ["LocalAIError", "QwenLocalLLMService"]
