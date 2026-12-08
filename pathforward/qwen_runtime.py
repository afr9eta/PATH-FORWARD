from __future__ import annotations

"""Gestion du moteur Qwen local basé sur llama.cpp.

La plateforme démarre llama-server elle-même. Il n'y a ni Ollama, ni clé API,
ni appel vers un service d'IA distant. Le modèle GGUF reste sur la machine qui
héberge Path Forward.
"""

import atexit
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


_PROCESS: subprocess.Popen | None = None
_LOCK = threading.Lock()
BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_MODEL_PATH = BASE_DIR / "models" / "Qwen3-0.6B-Q8_0.gguf"


def _is_local_url(base_url: str) -> bool:
    parsed = urlparse(base_url)
    return parsed.scheme in {"http", "https"} and parsed.hostname in {
        "127.0.0.1",
        "localhost",
        "::1",
    }


def _health_url(base_url: str) -> str:
    return base_url.rstrip("/") + "/health"


def _resolve_executable(value: str) -> str | None:
    candidate = str(value or "").strip() or "llama-server"
    path = Path(os.path.expandvars(candidate)).expanduser()
    if path.is_file():
        return str(path.resolve())
    return shutil.which(candidate) or shutil.which(candidate + ".exe")


def _resolve_model(value: str) -> str | None:
    """Résout uniquement un fichier GGUF local, sans accès à Hugging Face."""
    raw = str(value or "").strip()
    # Compatibilité avec les anciens config.json qui utilisaient encore -hf.
    if not raw or raw == "Qwen/Qwen3-0.6B-GGUF:Q8_0":
        path = DEFAULT_MODEL_PATH
    else:
        path = Path(os.path.expandvars(raw)).expanduser()
        if not path.is_absolute():
            path = BASE_DIR / path
    if path.is_file() and path.suffix.lower() == ".gguf":
        return str(path.resolve())
    return None


def qwen_status(
    model: str,
    base_url: str,
    *,
    executable: str = "llama-server",
    timeout: float = 1.5,
) -> dict[str, Any]:
    """Retourne un statut court sans démarrer ni télécharger le modèle."""
    if not _is_local_url(base_url):
        return {
            "ok": False,
            "available": False,
            "runtime": "llama.cpp",
            "error": "Adresse locale invalide.",
        }
    try:
        with urllib.request.urlopen(_health_url(base_url), timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8") or "{}")
            status_code = response.status
        ready = payload.get("status") in {"ok", "ready"} or status_code == 200
        return {
            "ok": True,
            "available": bool(ready),
            "runtime": "llama.cpp",
            "model": model,
        }
    except Exception:
        resolved_model = _resolve_model(model)
        return {
            "ok": True,
            "available": False,
            "runtime": "llama.cpp",
            "model": model,
            "installed": bool(_resolve_executable(executable)),
            "model_installed": bool(resolved_model),
            "model_path": resolved_model or str(DEFAULT_MODEL_PATH),
            "error": (
                None
                if resolved_model
                else "Fichier Qwen GGUF introuvable dans le dossier models."
            ),
        }


def _server_command(
    executable: str,
    model: str,
    base_url: str,
    context_size: int,
    threads: int,
    max_predict_tokens: int = 420,
) -> list[str]:
    parsed = urlparse(base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 11435
    command = [
        executable,
        "-m",
        model,
        "--host",
        host,
        "--port",
        str(port),
        "--ctx-size",
        str(max(512, context_size)),
        "--n-predict",
        str(max(128, max_predict_tokens)),
        "--gpu-layers",
        "0",
        "--jinja",
        "--no-webui",
        "--log-disable",
    ]
    if threads > 0:
        command.extend(["--threads", str(threads), "--threads-batch", str(threads)])
    return command


def start_qwen_runtime(
    *,
    model: str,
    base_url: str,
    executable: str = "llama-server",
    context_size: int = 4096,
    threads: int = 0,
    max_predict_tokens: int = 420,
    wait_seconds: float = 0.0,
) -> dict[str, Any]:
    """Démarre une seule instance locale de llama.cpp si nécessaire."""
    global _PROCESS
    current = qwen_status(model, base_url, executable=executable)
    if current.get("available"):
        return current
    if not _is_local_url(base_url):
        return current
    resolved = _resolve_executable(executable)
    if not resolved:
        return {
            "ok": True,
            "available": False,
            "runtime": "llama.cpp",
            "model": model,
            "error": "Moteur local non installé.",
        }
    resolved_model = _resolve_model(model)
    if not resolved_model:
        return {
            "ok": True,
            "available": False,
            "runtime": "llama.cpp",
            "model": model,
            "model_installed": False,
            "model_path": str(DEFAULT_MODEL_PATH),
            "error": "Fichier Qwen GGUF introuvable dans le dossier models.",
        }

    with _LOCK:
        if _PROCESS and _PROCESS.poll() is None:
            process = _PROCESS
        else:
            flags = 0
            startupinfo = None
            if os.name == "nt":
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            try:
                _PROCESS = subprocess.Popen(
                    _server_command(
                        resolved,
                        resolved_model,
                        base_url,
                        context_size,
                        max(0, threads),
                        max_predict_tokens=max_predict_tokens,
                    ),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                    startupinfo=startupinfo,
                    shell=False,
                )
                process = _PROCESS
            except OSError as exc:
                return {
                    "ok": True,
                    "available": False,
                    "runtime": "llama.cpp",
                    "model": model,
                    "error": str(exc),
                }

    if wait_seconds > 0:
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline and process.poll() is None:
            state = qwen_status(model, base_url, executable=executable)
            if state.get("available"):
                return state
            time.sleep(0.25)
    return {
        "ok": True,
        "available": False,
        "starting": process.poll() is None,
        "runtime": "llama.cpp",
        "model": model,
    }


def start_qwen_background(**kwargs: Any) -> threading.Thread:
    thread = threading.Thread(
        target=start_qwen_runtime,
        kwargs=kwargs,
        name="pathforward-qwen-runtime",
        daemon=True,
    )
    thread.start()
    return thread


def stop_qwen_runtime() -> None:
    global _PROCESS
    with _LOCK:
        process, _PROCESS = _PROCESS, None
    if not process or process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=3)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass


atexit.register(stop_qwen_runtime)
