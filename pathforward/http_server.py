from __future__ import annotations

"""Serveur HTTP local et compatibilité avec les routes de l'interface existante."""

import json
import ipaddress
import mimetypes
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from .ai_service import AIService
from .auth_service import SESSION_COOKIE, AuthService
from .backup_service import BackupService
from .config import Settings, load_settings
from .excel_service import ExcelService
from .qwen_llm_service import QwenLocalLLMService
from .plan_service import PlanService
from .ppt_service import PptService
from .utils import (
    EXCEL_EXTENSIONS,
    IMAGE_EXTENSIONS,
    PPT_EXTENSIONS,
    content_type,
    open_file,
    parse_multipart,
    safe_filename,
    safe_join,
)


# Visible dans les logs et l'API de diagnostic pour distinguer une ancienne
# instance encore ouverte sur le port, sans encombrer l'interface utilisateur.
APP_VERSION = "v56-fast-data-analyst"

PUBLIC_API_PATHS = {
    "/api/login", "/api/forgot-password", "/api/reset-with-temporary-password", "/api/app-info"
}
PUBLIC_STATIC_PATHS = {"/login.html", "/forgot-password.html"}
PASSWORD_CHANGE_PATHS = {
    "/api/me", "/api/logout", "/api/change-password", "/change-password.html", "/api/app-info"
}

ADMIN_ONLY_PATHS = {
    "/api/excel/open",
    "/api/excel/download",
    "/api/plan/master-info",
    "/api/backup/trash/empty",
}

SUPERADMIN_ONLY_PATHS = {
    "/api/plan/master-upload",
    "/api/backup/organize",
}

PROJECT_ONLY_PATHS = {
    "/api/backups/overview",
    "/api/backup/completeness",
}

SCOPED_PATHS = {
    "/api/plan",
    "/api/plan/master-slides",
    "/api/plan/master-slide-image",
    "/api/plan/master-open",
    "/api/plan/master-edit-slide",
    "/api/plan/master-rebuild",
    "/api/plan/import-detected",
    "/api/plan/list",
    "/api/plan/open",
    "/api/plan/download",
    "/api/plan/edit-ppt",
    "/api/plan/ppt-download",
    "/api/plan/ppt-open",
    "/api/backups",
    "/api/backup/links",
    "/api/backup/open",
    "/api/backup/download",
    "/api/pathforward/info",
    "/api/pathforward/list",
    "/api/pathforward/open",
    "/api/pathforward/download",
    "/api/backup/upload",
    "/api/backup/create",
    "/api/backup/delete",
    "/api/backup/restore",
    "/api/backup/link",
    "/api/pathforward/upload",
    "/api/pathforward/delete",
    "/api/plan/upload",
    "/api/plan/delete",
    "/api/plan/ppt-delete",
}

SIDE_EFFECT_GET_PATHS = {
    "/api/plan/master-open",
    "/api/plan/master-edit-slide",
    "/api/plan/master-rebuild",
    "/api/plan/import-detected",
    "/api/plan/open",
    "/api/plan/edit-ppt",
    "/api/plan/ppt-open",
    "/api/backup/open",
    "/api/excel/open",
    "/api/pathforward/open",
}


def security_headers(handler: BaseHTTPRequestHandler) -> None:
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "DENY")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
    handler.send_header("Cross-Origin-Opener-Policy", "same-origin")
    handler.send_header("Cross-Origin-Resource-Policy", "same-origin")
    handler.send_header(
        "Content-Security-Policy",
        "default-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; "
        "object-src 'none'; img-src 'self' data:; connect-src 'self'; "
        "script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' "
        "https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com",
    )
    try:
        if getattr(type(handler).context, "is_tls", False):
            handler.send_header("Strict-Transport-Security", "max-age=31536000")
    except Exception:
        pass


def json_response(handler: BaseHTTPRequestHandler, payload: dict, status: int = 200) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    security_headers(handler)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class RuntimeContext:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.excel = ExcelService(settings)
        self.plan = PlanService(settings)
        self.backups = BackupService(settings, self.excel)
        self.ppt = PptService(settings)
        self.auth = AuthService(settings)
        self.ai_model = QwenLocalLLMService(settings)
        self.ai = AIService(
            settings,
            self.excel,
            self.plan,
            self.backups,
            self.auth,
            ai_model=self.ai_model,
        )
        self.is_tls = bool(settings.tls_cert and settings.tls_key)


class AppHandler(BaseHTTPRequestHandler):
    context: RuntimeContext
    server_version = "PathForward"
    sys_version = ""
    _body_cache: bytes | None = None

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args))

    def send_error(self, code, message=None, explain=None):
        """Réponses courtes sans version Python, trace ni chemin local."""
        try:
            phrase = HTTPStatus(int(code)).phrase
        except (TypeError, ValueError):
            phrase = "Erreur"
        if self.path.partition("?")[0].startswith("/api/"):
            return json_response(self, {"ok": False, "error": phrase}, int(code))
        body = (
            "<!doctype html><html lang='fr'><meta charset='utf-8'>"
            f"<title>{int(code)} {phrase}</title><body><h1>{int(code)} {phrase}</h1></body></html>"
        ).encode("utf-8")
        self.send_response(int(code))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        security_headers(self)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @property
    def ctx(self) -> RuntimeContext:
        return type(self).context

    def _query(self):
        raw, _, query = self.path.partition("?")
        values = parse_qs(query)
        return unquote(raw), lambda key: values.get(key, [""])[0]

    def _raw_body(self) -> bytes:
        if self._body_cache is not None:
            return self._body_cache
        length = int(self.headers.get("Content-Length", "0") or 0)
        maximum = int(float(os.environ.get("PF_MAX_UPLOAD_MB", "100")) * 1024 * 1024)
        if length < 0 or length > maximum:
            raise ValueError("Requete trop volumineuse.")
        self._body_cache = self.rfile.read(length) if length else b""
        return self._body_cache

    def _body_json(self) -> dict:
        body = self._raw_body()
        if not body:
            return {}
        try:
            value = json.loads(body.decode("utf-8"))
            return value if isinstance(value, dict) else {}
        except (UnicodeDecodeError, ValueError):
            return {}

    def _cookies(self) -> dict[str, str]:
        result: dict[str, str] = {}
        try:
            parsed = SimpleCookie()
            parsed.load(self.headers.get("Cookie", ""))
            result = {name: morsel.value for name, morsel in parsed.items()}
        except Exception:
            pass
        return result

    def _token(self) -> str:
        return self._cookies().get(SESSION_COOKIE, "")

    def _current_user(self):
        return self.ctx.auth.session_user(
            self._token(), user_agent=self.headers.get("User-Agent", "")
        )

    def _client_key(self) -> str:
        return str(self.client_address[0] if self.client_address else "")

    def _same_origin_request(self) -> bool:
        if self.headers.get("Sec-Fetch-Site", "").casefold() == "cross-site":
            return False
        origin = self.headers.get("Origin", "").strip()
        if not origin:
            return True
        try:
            parsed = urlsplit(origin)
            expected_scheme = "https" if self.ctx.is_tls else "http"
            return (
                parsed.scheme.casefold() == expected_scheme
                and parsed.netloc.casefold() == self.headers.get("Host", "").casefold()
            )
        except ValueError:
            return False

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        security_headers(self)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _post_scope(self) -> tuple[str, str]:
        payload = self._body_json()
        if payload:
            return str(payload.get("project", "")), str(payload.get("sub", ""))
        try:
            fields, _files = self._multipart()
            return fields.get("project", ""), fields.get("sub", "")
        except Exception:
            return "", ""

    @staticmethod
    def _safe_scope_label(value: str) -> bool:
        text = str(value or "")
        return (
            len(text) <= 200
            and "\x00" not in text
            and "/" not in text
            and "\\" not in text
            and text not in {".", ".."}
        )

    def _guard(self, path: str, project: str = "", sub: str = ""):
        if path in PUBLIC_API_PATHS or path in PUBLIC_STATIC_PATHS:
            return {}
        user = self._current_user()
        if not user:
            if path.startswith("/api/"):
                json_response(self, {
                    "ok": False,
                    "error": "Session expiree. Reconnectez-vous.",
                    "authRequired": True,
                }, 401)
            else:
                self._redirect("/login.html")
            return None

        if user.get("must_change_password") and path not in PASSWORD_CHANGE_PATHS:
            if path.startswith("/api/"):
                json_response(self, {
                    "ok": False,
                    "error": "Vous devez changer votre mot de passe temporaire.",
                    "passwordChangeRequired": True,
                }, 403)
            else:
                self._redirect("/change-password.html")
            return None

        if not self._safe_scope_label(project) or not self._safe_scope_label(sub):
            json_response(self, {"ok": False, "error": "Nom de perimetre invalide."}, 400)
            return None
        if path in SIDE_EFFECT_GET_PATHS and not self._same_origin_request():
            json_response(self, {"ok": False, "error": "Origine de requete refusee."}, 403)
            return None

        if path in SUPERADMIN_ONLY_PATHS and not self.ctx.auth.is_superadmin(user):
            json_response(self, {"ok": False, "error": "Action reservee aux super administrateurs."}, 403)
            return None
        if path in ADMIN_ONLY_PATHS and not self.ctx.auth.is_admin(user):
            json_response(self, {"ok": False, "error": "Action reservee aux administrateurs."}, 403)
            return None
        if path in SCOPED_PATHS and (not project or not sub):
            json_response(self, {"ok": False, "error": "Projet ou sous-projet manquant."}, 400)
            return None
        if path in PROJECT_ONLY_PATHS and not project:
            json_response(self, {"ok": False, "error": "Projet manquant."}, 400)
            return None
        if project and not self.ctx.auth.can_access(user, project, sub or None):
            json_response(self, {"ok": False, "error": "Ce perimetre ne fait pas partie de vos acces."}, 403)
            return None
        return user

    def _csrf_guard(self) -> bool:
        if not self._same_origin_request():
            json_response(self, {"ok": False, "error": "Origine de requete refusee."}, 403)
            return False
        token = self._token()
        provided = self.headers.get("X-CSRF-Token", "")
        if not self.ctx.auth.validate_csrf(token, provided):
            json_response(self, {"ok": False, "error": "Jeton de securite invalide. Rechargez la page."}, 403)
            return False
        return True

    def _send_file(self, path: Path, download: bool = False) -> None:
        if not path.exists() or not path.is_file():
            self.send_error(404)
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type(path))
        self.send_header("Content-Length", str(len(data)))
        security_headers(self)
        if download:
            ascii_name = path.name.encode("ascii", "ignore").decode("ascii") or "backup"
            ascii_name = ascii_name.replace('"', "_").replace("\\", "_")
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(path.name)}',
            )
            self.send_header("X-Content-Type-Options", "nosniff")
        if path.name.casefold() in {
            "index.html", "login.html", "forgot-password.html", "change-password.html"
        }:
            # L'interface HTML doit toujours être relue après une mise à jour.
            # Cela évite qu'un navigateur réutilise une ancienne version du
            # JavaScript alors que le serveur Python a été remplacé.
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        elif path.suffix.casefold() in IMAGE_EXTENSIONS | {".css", ".js"}:
            self.send_header("Cache-Control", "public, max-age=3600")
        else:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _serve_static(self, path: str) -> None:
        if path in {"", "/"}:
            target = self.ctx.settings.static_dir / "index.html"
        else:
            parts = [part for part in Path(path.lstrip("/")).parts if part not in {"", ".", ".."}]
            target = safe_join(self.ctx.settings.static_dir, *parts)
        if not target or not target.exists() or not target.is_file():
            self.send_error(404)
            return
        self._send_file(target)

    # ---------- GET ----------
    def do_GET(self):
        path, get = self._query()
        try:
            user = self._guard(path, get("project"), get("sub"))
            if user is None:
                return
            if path == "/api/data":
                data = self.ctx.excel.load(force=get("force").casefold() in {"1", "true", "yes"})
                return json_response(self, self.ctx.auth.filter_data(user, data))
            if path == "/api/app-info":
                return json_response(self, {"ok": True, "version": APP_VERSION})
            if path == "/api/ai/status":
                status = self.ctx.ai_model.status(force=False)
                return json_response(self, {
                    "ok": True,
                    "enabled": bool(status.get("enabled")),
                    "available": bool(status.get("available")),
                    "mode": str(status.get("mode") or "python-secure"),
                    "model": str(status.get("model") or ""),
                    "message": str(status.get("message") or ""),
                })
            if path == "/api/me":
                csrf = self.ctx.auth.csrf_token(self._token())
                return json_response(self, {
                    "ok": True,
                    "user": self.ctx.auth.public_user(user, csrf_token=csrf),
                })
            if path == "/api/events":
                return self._events_stream()
            if path == "/api/plan":
                return self._get_plan(get("project"), get("sub"))
            if path == "/api/plan/master-info":
                return json_response(self, {"ok": True, **self.ctx.plan.master_info(get("project"), get("sub"))})
            if path == "/api/plan/master-slides":
                requested_project = get("project")
                requested_sub = get("sub")
                after_edit = get("afterEdit").casefold() in {"1", "true", "yes"}
                if after_edit:
                    # Ce chemin est réservé au retour d'une ouverture PowerPoint
                    # explicite. L'affichage normal ne lance jamais PowerPoint.
                    known_mtime = None
                    try:
                        known_mtime = int(get("knownMtime")) if get("knownMtime") else None
                    except ValueError:
                        known_mtime = None
                    data = self.ctx.plan.refresh_after_edit(requested_project, requested_sub, known_mtime=known_mtime)
                else:
                    data = self.ctx.plan.slides(requested_project, requested_sub, refresh=get("refresh").casefold() in {"1", "true", "yes"})
                return json_response(self, {
                    "ok": True,
                    "requestedProject": requested_project,
                    "requestedSub": requested_sub,
                    **data,
                })
            if path == "/api/plan/master-slide-image":
                image = self.ctx.plan.resolve_slide_image(get("project"), get("sub"), get("file"))
                return self._send_file(image) if image else self.send_error(404)
            if path == "/api/plan/master-open":
                return self._plan_master_open(get("project"), get("sub"))
            if path == "/api/plan/master-edit-slide":
                return self._plan_master_open(get("project"), get("sub"), get("slide"))
            if path == "/api/plan/master-rebuild":
                return self._plan_master_rebuild(get("project"), get("sub"))
            if path == "/api/plan/import-detected":
                return self._plan_import_detected(get("project"), get("sub"))
            if path == "/api/plan/master-download":
                return self._plan_master_download(get("project"), get("sub"))
            if path == "/api/plan/list":
                return json_response(self, {"ok": True, "items": self.ctx.plan.list_images(get("project"), get("sub")), "ppts": self.ctx.plan.list_plan_ppts(get("project"), get("sub"))})
            if path == "/api/plan/open":
                return self._open_path(self.ctx.plan.resolve_plan_path(get("project"), get("sub"), get("name")))
            if path == "/api/plan/download":
                return self._download_path(self.ctx.plan.resolve_plan_path(get("project"), get("sub"), get("name")))
            if path == "/api/plan/edit-ppt":
                return self._plan_edit_ppt(get("project"), get("sub"), get("name"))
            if path == "/api/plan/ppt-download":
                return self._plan_ppt_download(get("project"), get("sub"), get("name"))
            if path == "/api/plan/ppt-open":
                return self._open_path(self.ctx.plan.resolve_plan_ppt(get("project"), get("sub"), get("name")))
            if path == "/api/backups":
                force = get("refresh").casefold() in {"1", "true", "yes"}
                return json_response(self, {"ok": True, **self.ctx.backups.list_backups(get("project"), get("sub"), force=force, include_completeness=False)})
            if path == "/api/backups/overview":
                force = get("refresh").casefold() in {"1", "true", "yes"}
                items = self.ctx.backups.overview_for_project(get("project"), force=force)
                return json_response(self, {
                    "ok": True,
                    "items": self.ctx.auth.filter_project_items(user, get("project"), items),
                })
            if path == "/api/backup/completeness":
                force = get("refresh").casefold() in {"1", "true", "yes"}
                items = self.ctx.backups.completeness_for_project(get("project"), force=force)
                return json_response(self, {
                    "ok": True,
                    "items": self.ctx.auth.filter_project_items(user, get("project"), items),
                })
            if path == "/api/backup/links":
                return json_response(self, {
                    "ok": True,
                    "items": self.ctx.backups.list_links(
                        get("project"), get("sub"),
                        kpi=get("kpi") if get("kpi") else None,
                        period=get("period") if get("period") else None,
                    ),
                })
            if path == "/api/backup/open":
                return self._backup_open(get("project"), get("sub"), get("name"), get("scope"))
            if path == "/api/backup/download":
                return self._backup_download(get("project"), get("sub"), get("name"), get("scope"))
            if path == "/api/excel/open":
                return self._open_path(self.ctx.excel.excel_file)
            if path == "/api/excel/download":
                return self._download_path(self.ctx.excel.excel_file)
            if path == "/api/pathforward/info":
                return json_response(self, {"ok": True, **self.ctx.ppt.info(get("project"), get("sub"))})
            if path == "/api/pathforward/list":
                return json_response(self, {"ok": True, "items": self.ctx.ppt.list_platform(get("project"), get("sub")), **self.ctx.ppt.info(get("project"), get("sub"))})
            if path == "/api/pathforward/open":
                return self._pathforward_open(get("project"), get("sub"))
            if path == "/api/pathforward/download":
                return self._pathforward_download(get("project"), get("sub"))
            return self._serve_static(path)
        except Exception as exc:
            print(f"[HTTP] Erreur GET {path}: {type(exc).__name__}: {exc}")
            return json_response(self, {
                "ok": False,
                "error": "Erreur interne. Consultez le terminal du serveur.",
            }, 500)

    def _events_stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        security_headers(self)
        self.end_headers()
        # Une reconnexion EventSource ne doit pas forcer le rechargement de la
        # page. Le navigateur fait déjà son chargement initial via /api/data.
        last = self.ctx.excel.event_version
        last_keepalive = time.monotonic()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                current = self.ctx.excel.event_version
                if current != last:
                    payload = json.dumps({"type": "excel_updated", "version": current, "updated": time.strftime("%Y-%m-%d %H:%M:%S")}, ensure_ascii=False)
                    self.wfile.write(f"event: excel_updated\ndata: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last = current
                    last_keepalive = time.monotonic()
                elif time.monotonic() - last_keepalive >= 15:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    last_keepalive = time.monotonic()
                time.sleep(1)
        except Exception:
            return

    def _open_path(self, path: Path | None):
        if not path or not path.exists():
            return json_response(self, {"ok": False, "error": "Fichier introuvable."}, 404)
        try:
            open_file(path)
            return json_response(self, {"ok": True})
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 500)

    def _download_path(self, path: Path | None):
        if not path or not path.exists():
            self.send_error(404)
            return
        self._send_file(path, download=True)

    def _get_plan(self, project: str, sub: str):
        if self.ctx.plan.has_no_plan(project, sub):
            return json_response(self, {"ok": False, "error": self.ctx.plan.no_plan(project, sub)["message"]}, 404)
        image = self.ctx.plan.find_image(project, sub)
        if not image:
            return json_response(self, {"ok": False, "error": "Aucune image PNG/JPG disponible pour ce sous-scope."}, 404)
        self._send_file(image)

    def _plan_master_open(self, project: str, sub: str, slide: str = ""):
        try:
            path = self.ctx.plan.open_for_subscope(project, sub, int(slide) if slide else None)
            return json_response(self, {
                "ok": True,
                "fileName": path.name,
                # Envoyer le mtime en texte : les nanosecondes dépassent la
                # précision sûre d'un Number JavaScript.
                "sectionMtime": str(self.ctx.plan.section_mtime(path)),
                **self.ctx.plan.master_info(project, sub),
            })
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc), **self.ctx.plan.master_info(project, sub)}, 404)

    def _plan_master_rebuild(self, project: str, sub: str):
        if self.ctx.plan.has_no_plan(project, sub):
            return json_response(self, {
                "ok": False,
                "noPlan": True,
                "error": self.ctx.plan.no_plan(project, sub)["message"],
            }, 409)
        try:
            data = self.ctx.plan.rebuild(project, sub)
            return json_response(self, {"ok": True, "rebuilt": True, **data})
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc), **self.ctx.plan.master_info(project, sub)}, 500)

    def _plan_import_detected(self, project: str, sub: str):
        if self.ctx.plan.has_no_plan(project, sub):
            return json_response(self, {
                "ok": False,
                "noPlan": True,
                "requestedProject": project,
                "requestedSub": sub,
                "error": self.ctx.plan.no_plan(project, sub)["message"],
            }, 409)
        try:
            data = self.ctx.plan.import_detected_pages(project, sub)
            return json_response(self, {
                "ok": True,
                "imported": True,
                "requestedProject": project,
                "requestedSub": sub,
                **data,
            })
        except Exception as exc:
            return json_response(self, {
                "ok": False,
                "requestedProject": project,
                "requestedSub": sub,
                "error": str(exc),
            }, 500)

    def _plan_master_download(self, project: str, sub: str):
        try:
            if not project or not sub:
                if not self.ctx.auth.is_admin(self._current_user()):
                    return json_response(self, {"ok": False, "error": "Action reservee aux administrateurs."}, 403)
                path = self.ctx.plan.find_full_master()
            else:
                path = self.ctx.plan.download_for_subscope(project, sub)
            return self._download_path(path)
        except Exception:
            self.send_error(404)

    def _plan_edit_ppt(self, project: str, sub: str, name: str):
        try:
            path = self.ctx.plan.create_or_get_editable_ppt(project, sub, name)
            open_file(path)
            return json_response(self, {"ok": True, "name": path.name, "message": "PPT éditable créé/ouvert dans la plateforme."})
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 500)

    def _plan_ppt_download(self, project: str, sub: str, name: str):
        try:
            path = self.ctx.plan.create_or_get_editable_ppt(project, sub, name)
            return self._download_path(path)
        except Exception:
            self.send_error(404)

    def _backup_open(self, project: str, sub: str, name: str, scope: str):
        try:
            path = self.ctx.backups.open(project, sub, name, scope=scope or "platform")
            return json_response(self, {"ok": True, "fileName": path.name})
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 404)

    def _backup_download(self, project: str, sub: str, name: str, scope: str):
        path = self.ctx.backups.resolve(project, sub, name, scope=scope or "platform")
        return self._download_path(path)

    def _pathforward_open(self, project: str, sub: str):
        try:
            path = self.ctx.ppt.open(project, sub)
            return json_response(self, {"ok": True, "slideNo": self.ctx.settings.path_forward_slide_no, "fileName": path.name})
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 404)

    def _pathforward_download(self, project: str, sub: str):
        try:
            return self._download_path(self.ctx.ppt.ensure_platform(project, sub))
        except Exception:
            self.send_error(404)

    # ---------- POST ----------
    def do_POST(self):
        self._body_cache = None
        path = unquote(self.path.partition("?")[0])
        try:
            if path == "/api/login":
                return self._login()
            if path == "/api/forgot-password":
                return self._forgot_password()
            if path == "/api/reset-with-temporary-password":
                return self._reset_with_temporary_password()

            if path == "/api/ai/chat":
                if not self.headers.get("Content-Type", "").casefold().startswith("application/json"):
                    return json_response(self, {"ok": False, "error": "Format de question invalide."}, 415)
                try:
                    if int(self.headers.get("Content-Length", "0") or 0) > 16_384:
                        return json_response(self, {"ok": False, "error": "Question trop volumineuse."}, 413)
                except ValueError:
                    return json_response(self, {"ok": False, "error": "Requete invalide."}, 400)

            project, sub = ("", "")
            if path not in {"/api/logout", "/api/change-password", "/api/backup/unlink"}:
                project, sub = self._post_scope()
            user = self._guard(path, project, sub)
            if user is None:
                return
            if not self._csrf_guard():
                return

            if path == "/api/logout":
                return self._logout()
            if path == "/api/change-password":
                return self._change_password()
            if path == "/api/ai/chat":
                return self._ai_chat(user)
            if path == "/api/backup/upload":
                return self._backup_upload()
            if path == "/api/backup/create":
                return self._backup_create()
            if path == "/api/backup/delete":
                return self._backup_delete()
            if path == "/api/backup/restore":
                return self._backup_restore()
            if path == "/api/backup/organize":
                return self._backup_organize()
            if path == "/api/backup/trash/empty":
                return self._backup_empty_trash()
            if path == "/api/backup/link":
                return self._backup_link()
            if path == "/api/backup/unlink":
                return self._backup_unlink(user)
            if path == "/api/pathforward/upload":
                return self._pathforward_upload()
            if path == "/api/pathforward/delete":
                return self._pathforward_delete()
            if path == "/api/plan/upload":
                return self._plan_upload()
            if path == "/api/plan/master-upload":
                return self._master_upload()
            if path == "/api/plan/delete":
                return self._plan_delete()
            if path == "/api/plan/ppt-delete":
                return self._plan_ppt_delete()
            self.send_error(404)
        except ValueError as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            print(f"[HTTP] Erreur POST {path}: {type(exc).__name__}: {exc}")
            return json_response(self, {"ok": False, "error": "Erreur interne. Consultez le terminal du serveur."}, 500)

    def _cookie_value(self, token: str, max_age: int) -> str:
        parts = [
            f"{SESSION_COOKIE}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Strict",
            f"Max-Age={max_age}",
        ]
        if self.ctx.is_tls:
            parts.append("Secure")
        return "; ".join(parts)

    def _ai_chat(self, user: dict):
        payload = self._body_json()
        project = str(payload.get("project", "")).strip()
        sub = str(payload.get("sub", "")).strip()
        if bool(project) != bool(sub):
            raise ValueError("Le projet et le sous-projet doivent être fournis ensemble.")
        result = self.ctx.ai.answer(
            user,
            str(payload.get("message", "")),
            project=project,
            sub=sub,
            history=payload.get("history", []),
        )
        return json_response(self, result)

    def _login(self):
        if not self._same_origin_request():
            return json_response(self, {"ok": False, "error": "Origine de requete refusee."}, 403)
        if not self.headers.get("Content-Type", "").casefold().startswith("application/json"):
            return json_response(self, {"ok": False, "error": "Format de connexion invalide."}, 415)
        try:
            if int(self.headers.get("Content-Length", "0") or 0) > 16_384:
                return json_response(self, {"ok": False, "error": "Requete trop volumineuse."}, 413)
        except ValueError:
            return json_response(self, {"ok": False, "error": "Requete invalide."}, 400)
        payload = self._body_json()
        token, user, error = self.ctx.auth.login(
            str(payload.get("login", "")),
            str(payload.get("password", "")),
            client_key=self._client_key(),
            user_agent=self.headers.get("User-Agent", ""),
        )
        if not token or not user:
            return json_response(self, {"ok": False, "error": error}, 401)
        body = json.dumps({
            "ok": True,
            "user": self.ctx.auth.public_user(user),
        }, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Set-Cookie", self._cookie_value(token, int(self.ctx.auth.absolute_seconds)))
        self.send_header("Cache-Control", "no-store")
        security_headers(self)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _forgot_password(self):
        """Enregistre une demande admin sans divulguer l'existence du compte."""
        if not self._same_origin_request():
            return json_response(self, {"ok": False, "error": "Origine de requete refusee."}, 403)
        if not self.headers.get("Content-Type", "").casefold().startswith("application/json"):
            return json_response(self, {"ok": False, "error": "Format de requete invalide."}, 415)
        try:
            if int(self.headers.get("Content-Length", "0") or 0) > 16_384:
                return json_response(self, {"ok": False, "error": "Requete trop volumineuse."}, 413)
        except ValueError:
            return json_response(self, {"ok": False, "error": "Requete invalide."}, 400)
        payload = self._body_json()
        self.ctx.auth.request_password_reset(
            str(payload.get("login", "")), client_key=self._client_key()
        )
        return json_response(self, {
            "ok": True,
            "message": (
                "Si ce compte existe et est actif, la demande a ete enregistree. "
                "L'administrateur doit la traiter avec le programme 08 sur le "
                "PC qui heberge Path Forward."
            ),
        })

    def _reset_with_temporary_password(self):
        if not self._same_origin_request():
            return json_response(self, {"ok": False, "error": "Origine de requete refusee."}, 403)
        if not self.headers.get("Content-Type", "").casefold().startswith("application/json"):
            return json_response(self, {"ok": False, "error": "Format de requete invalide."}, 415)
        try:
            if int(self.headers.get("Content-Length", "0") or 0) > 16_384:
                return json_response(self, {"ok": False, "error": "Requete trop volumineuse."}, 413)
        except ValueError:
            return json_response(self, {"ok": False, "error": "Requete invalide."}, 400)
        payload = self._body_json()
        try:
            self.ctx.auth.reset_with_temporary_password(
                str(payload.get("login", "")),
                str(payload.get("temporaryPassword", "")),
                str(payload.get("newPassword", "")),
                client_key=self._client_key(),
            )
        except ValueError as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 400)
        return json_response(self, {
            "ok": True,
            "message": "Mot de passe personnel enregistre. Vous pouvez maintenant vous connecter.",
        })

    def _logout(self):
        self.ctx.auth.logout(self._token(), client_key=self._client_key())
        body = json.dumps({"ok": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Set-Cookie", self._cookie_value("", 0))
        self.send_header("Cache-Control", "no-store")
        security_headers(self)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _change_password(self):
        payload = self._body_json()
        try:
            user = self.ctx.auth.change_password(
                self._token(),
                str(payload.get("currentPassword", "")),
                str(payload.get("newPassword", "")),
                user_agent=self.headers.get("User-Agent", ""),
                client_key=self._client_key(),
            )
        except PermissionError as exc:
            return json_response(self, {"ok": False, "error": str(exc), "authRequired": True}, 401)
        except ValueError as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 400)
        csrf = self.ctx.auth.csrf_token(self._token())
        return json_response(self, {
            "ok": True,
            "message": "Mot de passe modifie.",
            "user": self.ctx.auth.public_user(user, csrf_token=csrf),
        })

    def _multipart(self):
        ctype = self.headers.get("Content-Type", "")
        match = re.search(r"boundary=([^;]+)", ctype)
        if "multipart/form-data" not in ctype or not match:
            raise ValueError("Format multipart invalide.")
        body = self._raw_body()
        return parse_multipart(body, match.group(1).strip().strip('"').encode())

    def _backup_create(self):
        payload = self._body_json()
        project, sub, kind = payload.get("project", ""), payload.get("sub", ""), payload.get("kind", "")
        if not project or not sub:
            return json_response(self, {"ok": False, "error": "Projet ou sous-scope manquant."}, 400)
        try:
            path = self.ctx.backups.create(project, sub, kind)
            open_file(path)
            return json_response(self, {"ok": True, "name": path.name, "message": "Backup créé et ouvert. Il est enregistré dans la plateforme."})
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 500)

    def _backup_upload(self):
        fields, files = self._multipart()
        project, sub = fields.get("project", ""), fields.get("sub", "")
        if not project or not sub or "file" not in files:
            return json_response(self, {"ok": False, "error": "Champs manquants."}, 400)
        try:
            path = self.ctx.backups.upload(project, sub, files["file"][0], files["file"][1])
            return json_response(self, {"ok": True, "name": path.name})
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 400)

    def _backup_delete(self):
        payload = self._body_json()
        if payload.get("scope", "platform") == "source":
            return json_response(self, {"ok": False, "error": "Les backups source sont en lecture seule."}, 403)
        try:
            self.ctx.backups.delete(payload.get("project", ""), payload.get("sub", ""), payload.get("name", ""))
            return json_response(self, {"ok": True})
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 404)

    def _backup_restore(self):
        payload = self._body_json()
        try:
            path = self.ctx.backups.restore(
                payload.get("project", ""), payload.get("sub", ""), payload.get("name", "")
            )
            return json_response(self, {"ok": True, "name": path.name, "message": "Backup restauré dans la plateforme."})
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 404)

    def _backup_organize(self):
        payload = self._body_json()
        try:
            result = self.ctx.backups.organize_platform(
                payload.get("project", ""), payload.get("sub", "")
            )
            return json_response(self, {"ok": True, **result})
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 500)

    def _backup_empty_trash(self):
        payload = self._body_json()
        try:
            result = self.ctx.backups.empty_trash(
                payload.get("project", ""), payload.get("sub", "")
            )
            return json_response(self, {"ok": True, **result})
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 400)

    def _backup_link(self):
        payload = self._body_json()
        try:
            row_index = payload.get("rowIndex")
            row_index = int(row_index) if row_index is not None and str(row_index).strip() else None
            item = self.ctx.backups.link_backup(
                payload.get("project", ""), payload.get("sub", ""),
                payload.get("kpi", ""), payload.get("period", ""),
                payload.get("name", ""), payload.get("scope", "platform"), row_index,
            )
            return json_response(self, {"ok": True, "item": item})
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 400)

    def _backup_unlink(self, user):
        payload = self._body_json()
        link_id = payload.get("id", "")
        link = self.ctx.backups.get_link(link_id)
        if not link:
            return json_response(self, {"ok": False, "error": "Lien KPI introuvable."}, 404)
        if not self.ctx.auth.can_access(
            user, str(link.get("project", "")), str(link.get("sub", ""))
        ):
            return json_response(self, {"ok": False, "error": "Ce lien ne fait pas partie de vos acces."}, 403)
        if not self.ctx.backups.unlink_backup(link_id):
            return json_response(self, {"ok": False, "error": "Lien KPI introuvable."}, 404)
        return json_response(self, {"ok": True})

    def _pathforward_upload(self):
        fields, files = self._multipart()
        project, sub = fields.get("project", ""), fields.get("sub", "")
        if not project or not sub or "file" not in files:
            return json_response(self, {"ok": False, "error": "Champs manquants."}, 400)
        try:
            path = self.ctx.ppt.upload(project, sub, files["file"][0], files["file"][1])
            return json_response(self, {"ok": True, "name": path.name})
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 400)

    def _pathforward_delete(self):
        payload = self._body_json()
        count = self.ctx.ppt.delete_all(payload.get("project", ""), payload.get("sub", ""))
        if not count:
            return json_response(self, {"ok": False, "error": "Aucun PPT plateforme à supprimer."}, 404)
        return json_response(self, {"ok": True, "deleted": count})

    def _plan_upload(self):
        fields, files = self._multipart()
        project, sub = fields.get("project", ""), fields.get("sub", "")
        replace = fields.get("replace", "0") == "1"
        if not project or not sub or "file" not in files:
            return json_response(self, {"ok": False, "error": "Champs manquants."}, 400)
        if self.ctx.plan.has_no_plan(project, sub):
            return json_response(self, {
                "ok": False,
                "noPlan": True,
                "error": self.ctx.plan.no_plan(project, sub)["message"],
            }, 409)
        filename, content = files["file"]
        if Path(filename).suffix.casefold() not in IMAGE_EXTENSIONS:
            return json_response(self, {"ok": False, "error": "Seules les images PNG/JPG/JPEG/WEBP/GIF sont acceptées."}, 400)
        directories = self.ctx.plan._scope_dirs(project, sub)
        directory = directories[0] if directories else self.ctx.settings.plan_dir / project / sub
        directory.mkdir(parents=True, exist_ok=True)
        if replace:
            trash = self.ctx.settings.deleted_dir / "plan_de_saisie" / project / sub
            trash.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            for old in list(directory.iterdir()):
                if old.is_file() and old.suffix.casefold() in IMAGE_EXTENSIONS:
                    shutil.move(str(old), str(trash / f"{old.stem}__{stamp}{old.suffix}"))
        destination = safe_join(directory, Path(filename).name)
        if not destination:
            return json_response(self, {"ok": False, "error": "Nom de fichier refusé."}, 400)
        if destination.exists() and not replace:
            destination = directory / f"{destination.stem}__{time.strftime('%Y%m%d_%H%M%S')}{destination.suffix}"
        destination.write_bytes(content)
        self.ctx.plan.clear_cache(project, sub)
        return json_response(self, {"ok": True, "name": destination.name})

    def _plan_delete(self):
        payload = self._body_json()
        path = self.ctx.plan.resolve_plan_path(payload.get("project", ""), payload.get("sub", ""), payload.get("name", ""))
        if not path:
            return json_response(self, {"ok": False, "error": "Image introuvable."}, 404)
        trash = self.ctx.settings.deleted_dir / "plan_de_saisie" / payload.get("project", "") / payload.get("sub", "")
        trash.mkdir(parents=True, exist_ok=True)
        destination = trash / f"{path.stem}__{time.strftime('%Y%m%d_%H%M%S')}{path.suffix}"
        shutil.move(str(path), str(destination))
        self.ctx.plan.clear_cache(payload.get("project", ""), payload.get("sub", ""))
        return json_response(self, {"ok": True})

    def _plan_ppt_delete(self):
        payload = self._body_json()
        path = self.ctx.plan.resolve_plan_ppt(payload.get("project", ""), payload.get("sub", ""), payload.get("name", ""))
        if not path:
            return json_response(self, {"ok": False, "error": "PPT introuvable."}, 404)
        trash = self.ctx.settings.deleted_dir / "plan_de_saisie_ppt" / payload.get("project", "") / payload.get("sub", "")
        trash.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(trash / f"{path.stem}__{time.strftime('%Y%m%d_%H%M%S')}{path.suffix}"))
        return json_response(self, {"ok": True})

    def _master_upload(self):
        _fields, files = self._multipart()
        if "file" not in files:
            return json_response(self, {"ok": False, "error": "Fichier manquant."}, 400)
        filename, content = files["file"]
        try:
            path = self.ctx.plan.replace_master(filename, content)
            return json_response(self, {"ok": True, "name": path.name, "message": "Master global validé et enregistré."})
        except Exception as exc:
            return json_response(self, {"ok": False, "error": str(exc)}, 400)


def _loopback_host(host: str) -> bool:
    value = str(host or "").strip().casefold()
    if value in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def main() -> None:
    settings = load_settings()
    settings.ensure_dirs()

    tls_enabled = bool(settings.tls_cert and settings.tls_key)
    if bool(settings.tls_cert) != bool(settings.tls_key):
        raise RuntimeError("PF_TLS_CERT et PF_TLS_KEY doivent etre configures ensemble.")
    if tls_enabled and (not settings.tls_cert.exists() or not settings.tls_key.exists()):
        raise RuntimeError("Certificat ou cle TLS introuvable.")
    if not _loopback_host(settings.host) and not tls_enabled and not settings.allow_insecure_network:
        raise RuntimeError(
            "Demarrage reseau refuse sans HTTPS. Configurez PF_TLS_CERT/PF_TLS_KEY, "
            "ou gardez HOST=127.0.0.1 pour un usage local."
        )

    context = RuntimeContext(settings)
    if context.ai_model.enabled and context.ai_model.auto_start:
        context.ai_model.start_runtime(background=True)
    AppHandler.context = context
    master = context.plan.find_full_master()
    master_count = context.plan._slide_count(master) if master else None
    print(f"[Path Forward] Version application : {APP_VERSION}")
    print(f"[Path Forward] Code exécuté depuis : {Path(__file__).resolve().parent.parent}")
    print(f"[AUTH] Comptes actifs : {len([u for u in context.auth.all_users() if u.get('active')])}")
    print(f"[AUTH] Stockage comptes : {context.auth.users_file.parent.name}/{context.auth.users_file.name}")
    print("[AI] Assistant Path Forward : moteur data analyst Python + Qwen local pour demandes ambiguës")
    print(f"[AI] Service de rédaction : {context.ai_model.startup_summary()}")
    print(f"[AI] Base questions/réponses : {context.ai.knowledge_file.parent.name}/{context.ai.knowledge_file.name}")
    print(
        f"[AUTH] Liste identifiants : {context.auth.credentials_csv_file.parent.name}/"
        f"{context.auth.credentials_csv_file.name}"
    )
    print(f"[AUTH] Demandes mot de passe en attente : {context.auth.pending_password_reset_count()}")
    if context.auth.load_error:
        print(f"[AUTH] ATTENTION : {context.auth.load_error}")
    settings.startup_log(str(master) if master else "", master_count)
    if not (settings.static_dir / "index.html").exists():
        print(f"[Path Forward] ATTENTION : static/index.html manquant dans {settings.static_dir}")
    context.excel.load(force=True)
    context.excel.start_watcher()
    server = ThreadingHTTPServer((settings.host, settings.port), AppHandler)
    if tls_enabled:
        tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_context.minimum_version = ssl.TLSVersion.TLSv1_2
        tls_context.load_cert_chain(str(settings.tls_cert), str(settings.tls_key))
        server.socket = tls_context.wrap_socket(server.socket, server_side=True)
    elif not _loopback_host(settings.host):
        print("[SECURITE] ATTENTION : acces reseau HTTP explicitement autorise, cookies non Secure.")
    # Une URL de lancement différente à chaque livraison contourne aussi un
    # ancien onglet conservé par le navigateur, sans modifier les routes API.
    scheme = "https" if tls_enabled else "http"
    browser_host = "127.0.0.1" if settings.host in {"0.0.0.0", "::"} else settings.host
    url = f"{scheme}://{browser_host}:{settings.port}/?build={APP_VERSION}"
    print(f"[Path Forward] Serveur : {url}")
    try:
        if sys.platform.startswith("win"):
            subprocess.Popen(["cmd", "/c", "start", "", url], shell=False)
    except Exception:
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        context.excel.stop_watcher()
        server.server_close()
