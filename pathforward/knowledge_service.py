from __future__ import annotations

"""Index Knowledge lexical, léger et entièrement local.

Ce module ne contient aucun modèle et ne lance aucun service externe. Il classe
les réponses validées et les documents Knowledge avant l'appel API facultatif.
"""

import re
import threading
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .utils import slug


MAX_DOCUMENT_FILES = 40
MAX_DOCUMENT_BYTES = 1_000_000
MAX_DOCUMENT_CHUNKS = 500
ALLOWED_KNOWLEDGE_EXTENSIONS = {".txt", ".md", ".csv", ".json"}


def _bounded_int(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


class KnowledgeService:
    """Récupération lexicale locale, sans modèle lourd ni dépendance externe."""

    def __init__(self, settings):
        self.settings = settings
        raw = settings.raw.get("local_ai", {}) if isinstance(settings.raw, dict) else {}
        raw = raw if isinstance(raw, dict) else {}
        self.top_k = _bounded_int(raw.get("knowledge_top_k"), 1, 10, 5)
        self.knowledge_docs_dir = Path(settings.platform_dir) / "ai" / "knowledge_docs"
        self.knowledge_docs_dir.mkdir(parents=True, exist_ok=True)
        self._knowledge_lock = threading.RLock()
        self._documents_signature: tuple[tuple[str, int, int], ...] = ()
        self._document_chunks: list[dict[str, str]] = []

    @staticmethod
    def _chunks(text: str, size: int = 1_200, overlap: int = 160) -> list[str]:
        cleaned = re.sub(r"\r\n?", "\n", text)
        cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
        if not cleaned:
            return []
        chunks: list[str] = []
        start = 0
        while start < len(cleaned) and len(chunks) < MAX_DOCUMENT_CHUNKS:
            end = min(len(cleaned), start + size)
            if end < len(cleaned):
                boundary = max(
                    cleaned.rfind("\n", start, end),
                    cleaned.rfind(". ", start, end),
                )
                if boundary > start + size // 2:
                    end = boundary + 1
            chunk = cleaned[start:end].strip()
            if chunk:
                chunks.append(chunk)
            if end >= len(cleaned):
                break
            start = max(start + 1, end - overlap)
        return chunks

    def _load_document_chunks(self) -> list[dict[str, str]]:
        try:
            files = sorted(
                (
                    path
                    for path in self.knowledge_docs_dir.iterdir()
                    if path.is_file()
                    and path.suffix.casefold() in ALLOWED_KNOWLEDGE_EXTENSIONS
                ),
                key=lambda path: path.name.casefold(),
            )[:MAX_DOCUMENT_FILES]
        except OSError:
            files = []

        signature_parts: list[tuple[str, int, int]] = []
        for path in files:
            try:
                stat = path.stat()
                signature_parts.append((path.name.casefold(), stat.st_mtime_ns, stat.st_size))
            except OSError:
                continue
        signature = tuple(sorted(signature_parts))
        with self._knowledge_lock:
            if signature == self._documents_signature:
                return list(self._document_chunks)

        result: list[dict[str, str]] = []
        for path in files:
            try:
                if path.stat().st_size > MAX_DOCUMENT_BYTES:
                    continue
                text = path.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            for index, chunk in enumerate(self._chunks(text), 1):
                result.append(
                    {
                        "source": f"Document Knowledge : {path.name} (partie {index})",
                        "text": chunk,
                    }
                )
                if len(result) >= MAX_DOCUMENT_CHUNKS:
                    break
            if len(result) >= MAX_DOCUMENT_CHUNKS:
                break

        with self._knowledge_lock:
            self._documents_signature = signature
            self._document_chunks = result
        return list(result)

    @staticmethod
    def _retrieval_score(question: str, content: str) -> float:
        query_slug = slug(question)
        content_slug = slug(content)
        query_tokens = {token for token in query_slug.split("_") if len(token) > 1}
        content_tokens = {token for token in content_slug.split("_") if len(token) > 1}
        if not query_tokens or not content_tokens:
            return 0.0
        overlap = len(query_tokens & content_tokens)
        coverage = overlap / len(query_tokens)
        precision = overlap / min(len(content_tokens), 40)
        sequence = SequenceMatcher(
            None, query_slug[:500], content_slug[:1_500]
        ).ratio()
        exact_bonus = 0.35 if query_slug and query_slug in content_slug else 0.0
        return coverage * 0.58 + precision * 0.17 + sequence * 0.25 + exact_bonus

    def _rank_candidates(
        self, question: str, candidates: list[dict[str, str]]
    ) -> list[dict[str, str]]:
        ranked = [
            (self._retrieval_score(question, item["text"]), item)
            for item in candidates
        ]
        ranked.sort(key=lambda item: item[0], reverse=True)
        return [
            dict(item)
            for score, item in ranked[: self.top_k]
            if score >= 0.08
        ]

    def retrieve(
        self, question: str, faq_entries: list[dict[str, Any]]
    ) -> list[dict[str, str]]:
        candidates: list[dict[str, str]] = []
        for entry in faq_entries:
            questions = entry.get("questions", [])
            answer = str(entry.get("answer", "")).strip()
            if not answer:
                continue
            question_text = " | ".join(
                str(value) for value in questions if str(value).strip()
            )
            candidates.append(
                {
                    "source": f"Base Q/R : {entry.get('id', 'faq')}",
                    "text": (
                        f"Questions associées : {question_text}\n"
                        f"Réponse validée : {answer}"
                    ),
                }
            )
        candidates.extend(self._load_document_chunks())
        return self._rank_candidates(question, candidates)

    @staticmethod
    def _safe_history(history: Any) -> list[dict[str, str]]:
        result: list[dict[str, str]] = []
        if not isinstance(history, list):
            return result
        for item in history[-8:]:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role", "")).casefold()
            content = str(item.get("content", "")).strip()
            if role in {"user", "assistant"} and content:
                result.append({"role": role, "content": content[:1_000]})
        return result
