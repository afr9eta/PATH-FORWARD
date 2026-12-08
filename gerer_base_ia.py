"""Administration locale de la base questions/réponses Path Forward.

Commandes :
  python gerer_base_ia.py ajouter
  python gerer_base_ia.py lister
  python gerer_base_ia.py ouvrir

La base est unique dans ``platform_data/ai/knowledge.json``. L'assistant la
relit automatiquement après chaque modification, sans redémarrage.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from pathforward.config import load_settings
from pathforward.utils import open_file, slug


APP_DIR = Path(__file__).resolve().parent
SETTINGS = load_settings()
KNOWLEDGE_FILE = SETTINGS.platform_dir / "ai" / "knowledge.json"
BUNDLED_FILE = APP_DIR / "bundled_assets" / "ai" / "knowledge.json"


def ensure_file() -> None:
    KNOWLEDGE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if KNOWLEDGE_FILE.exists():
        return
    if BUNDLED_FILE.exists():
        data = json.loads(BUNDLED_FILE.read_text(encoding="utf-8-sig"))
    else:
        data = {"version": 1, "entries": []}
    save(data)


def load() -> dict:
    ensure_file()
    try:
        data = json.loads(KNOWLEDGE_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Base Q/R illisible : {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise RuntimeError("Format invalide : la clé entries doit être une liste.")
    return data


def save(data: dict) -> None:
    KNOWLEDGE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = KNOWLEDGE_FILE.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(KNOWLEDGE_FILE)


def ajouter() -> None:
    data = load()
    question = input("Question principale : ").strip()
    if len(question) < 4:
        print("Question trop courte.")
        return
    variants_raw = input("Autres formulations séparées par ; (facultatif) : ").strip()
    variants = [value.strip() for value in variants_raw.split(";") if value.strip()]
    answer = input("Réponse validée : ").strip()
    if len(answer) < 4:
        print("Réponse trop courte.")
        return
    questions = []
    seen: set[str] = set()
    for value in [question, *variants]:
        key = slug(value)
        if key and key not in seen:
            seen.add(key)
            questions.append(value[:500])
    entry_id = f"custom_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
    data["entries"].append({
        "id": entry_id,
        "questions": questions[:30],
        "answer": answer[:4_000],
        "createdAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })
    save(data)
    print(f"\n[OK] Question/réponse ajoutée dans {KNOWLEDGE_FILE.name}.")
    print("Elle est disponible immédiatement dans le chatbot.")


def lister() -> None:
    entries = load().get("entries", [])
    print(f"\n{len(entries)} réponse(s) dans la base IA :\n")
    for index, entry in enumerate(entries, 1):
        questions = entry.get("questions", [])
        first = questions[0] if isinstance(questions, list) and questions else "?"
        print(f"  {index}. {first}")


def ouvrir() -> None:
    ensure_file()
    print(f"Base Q/R : {KNOWLEDGE_FILE}")
    try:
        open_file(KNOWLEDGE_FILE)
    except Exception:
        print("Ouverture automatique impossible. Ouvrez le fichier manuellement.")


COMMANDS = {"ajouter": ajouter, "lister": lister, "ouvrir": ouvrir}


def main() -> None:
    command = (sys.argv[1] if len(sys.argv) > 1 else "").casefold()
    action = COMMANDS.get(command)
    if not action:
        print(__doc__)
        raise SystemExit(2)
    action()


if __name__ == "__main__":
    main()

