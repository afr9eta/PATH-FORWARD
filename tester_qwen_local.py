from __future__ import annotations

import json

from pathforward.config import load_settings
from pathforward.qwen_llm_service import QwenLocalLLMService


def main() -> int:
    settings = load_settings()
    service = QwenLocalLLMService(settings)
    print("PATH FORWARD - DIAGNOSTIC QWEN LOCAL")
    print(f"Modele : {service.model_path}")
    print(f"Serveur : {service.base_url}")
    print("Demarrage du moteur local...")
    start = service.start_runtime(background=False, wait_seconds=30)
    print(json.dumps(start, ensure_ascii=False, indent=2))
    diagnostic = service.connection_diagnostic()
    print("\nDiagnostic JSON :")
    print(json.dumps(diagnostic, ensure_ascii=False, indent=2))
    if diagnostic.get("available") and diagnostic.get("structured_output"):
        print("\nSUCCES : Qwen local fonctionne sans cle API.")
        return 0
    print("\nECHEC : consultez le message ci-dessus.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
