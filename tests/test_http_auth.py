from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

from pathforward.auth_service import AuthService, hash_password, write_users_document
from pathforward.http_server import AppHandler, ThreadingHTTPServer


class FakeExcel:
    event_version = 1
    excel_file = None

    def load(self, force=False):
        return {
            "ok": True,
            "updated": "2026-07-16 12:00:00",
            "projects": [
                {"label": "Go to market strategy", "subs": [
                    {"name": "MOROCCO", "headers": [], "rows": []},
                    {"name": "GERMANY", "headers": [], "rows": []},
                ]},
                {"label": "All", "subs": [{"name": "All", "headers": [], "rows": []}]},
            ],
        }


class FakeBackups:
    def list_backups(self, project, sub, force=False, include_completeness=False):
        return {"project": project, "sub": sub, "source": [], "platform": []}


class FakeAI:
    def answer(self, user, question, project="", sub="", history=None):
        del user, history
        return {
            "ok": True,
            "intent": "test",
            "answer": f"Réponse autorisée pour {sub}: {question}",
            "project": project,
            "sub": sub,
        }


class FakeLocalLLM:
    def status(self, force=False):
        del force
        return {
            "enabled": True,
            "available": True,
            "mode": "cloud-api",
            "model": "test-local:latest",
            "message": "Modèle local disponible.",
        }


class HttpAuthenticationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        base = Path(cls.temp.name)
        users_file = base / "platform_data" / "auth" / "users.json"
        write_users_document(users_file, {"users": [
            {
                "email": "owner@example.test",
                "name": "Morocco Owner",
                "role": "user",
                "password": hash_password("PortableOwnerPass!123", iterations=100_000),
                "scopes": ["MOROCCO"],
                "active": True,
                "must_change_password": False,
            },
            {
                "email": "temporary@example.test",
                "name": "Temporary User",
                "role": "user",
                "password": hash_password("InitialTemporary!123", iterations=100_000),
                "scopes": ["GERMANY"],
                "active": True,
                "must_change_password": True,
            },
        ]})
        settings = SimpleNamespace(
            base_dir=base,
            platform_dir=base / "platform_data",
            static_dir=Path(__file__).resolve().parents[1] / "static",
            raw={},
        )
        context = SimpleNamespace(
            settings=settings,
            auth=AuthService(settings),
            excel=FakeExcel(),
            backups=FakeBackups(),
            ai=FakeAI(),
            ai_model=FakeLocalLLM(),
            is_tls=False,
        )
        AppHandler.context = context
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), AppHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)
        cls.temp.cleanup()

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        result = response.status, dict(response.getheaders()), data
        connection.close()
        return result

    def login(self):
        body = json.dumps({
            "login": "owner@example.test",
            "password": "PortableOwnerPass!123",
        })
        status, headers, data = self.request(
            "POST", "/api/login", body,
            {"Content-Type": "application/json", "User-Agent": "http-unit-test"},
        )
        self.assertEqual(status, 200, data)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        return cookie

    def test_authentication_scope_csrf_and_headers(self):
        status, _headers, _data = self.request("GET", "/api/data")
        self.assertEqual(status, 401)
        status, headers, _data = self.request("GET", "/login.html")
        self.assertEqual(status, 200)
        self.assertIn("Content-Security-Policy", headers)
        status, headers, forgot_page = self.request("GET", "/forgot-password.html")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store, no-cache, must-revalidate, max-age=0")
        forgot_html = forgot_page.decode("utf-8")
        self.assertIn('id="requestTab" class="active"', forgot_html)
        self.assertIn('id="requestForm" class="mode" autocomplete="on">', forgot_html)
        self.assertIn('id="temporaryForm" class="mode" autocomplete="on" hidden', forgot_html)

        forgot_headers = {"Content-Type": "application/json", "User-Agent": "http-unit-test"}
        status, _headers, known_data = self.request(
            "POST", "/api/forgot-password",
            json.dumps({"login": "owner@example.test"}), forgot_headers,
        )
        self.assertEqual(status, 200)
        status, _headers, unknown_data = self.request(
            "POST", "/api/forgot-password",
            json.dumps({"login": "unknown@example.test"}), forgot_headers,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(known_data)["message"], json.loads(unknown_data)["message"])
        status, _headers, _data = self.request(
            "POST", "/api/forgot-password",
            json.dumps({"login": "owner@example.test"}),
            {**forgot_headers, "Origin": "https://example.invalid"},
        )
        self.assertEqual(status, 403)

        status, _headers, data = self.request(
            "POST", "/api/reset-with-temporary-password",
            json.dumps({
                "login": "temporary@example.test",
                "temporaryPassword": "InitialTemporary!123",
                "newPassword": "PersonalReplacement!456",
            }), forgot_headers,
        )
        self.assertEqual(status, 200, data)
        status, _headers, _data = self.request(
            "POST", "/api/reset-with-temporary-password",
            json.dumps({
                "login": "temporary@example.test",
                "temporaryPassword": "InitialTemporary!123",
                "newPassword": "AnotherReplacement!789",
            }), forgot_headers,
        )
        self.assertEqual(status, 400)

        cookie = self.login()
        common = {"Cookie": cookie, "User-Agent": "http-unit-test"}
        status, _headers, app_info = self.request("GET", "/api/app-info")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(app_info)["version"], "v56-fast-data-analyst")

        status, _headers, index_page = self.request("GET", "/", headers=common)
        self.assertEqual(status, 200)
        self.assertIn("Assistant Path Forward", index_page.decode("utf-8"))

        status, _headers, data = self.request("GET", "/api/me", headers=common)
        self.assertEqual(status, 200)
        csrf = json.loads(data)["user"]["csrfToken"]

        status, _headers, local_status = self.request(
            "GET", "/api/ai/status", headers=common
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(local_status)["available"])
        self.assertEqual(json.loads(local_status)["model"], "test-local:latest")

        ai_body = json.dumps({
            "message": "Analyse Morocco",
            "project": "Go to market strategy",
            "sub": "MOROCCO",
            "history": [{"role": "user", "content": "Bonjour"}],
        })
        status, _headers, _data = self.request(
            "POST", "/api/ai/chat", ai_body,
            {**common, "Content-Type": "application/json"},
        )
        self.assertEqual(status, 403)  # CSRF obligatoire
        status, _headers, _data = self.request(
            "POST", "/api/ai/chat", ai_body,
            {**common, "Content-Type": "text/plain", "X-CSRF-Token": csrf},
        )
        self.assertEqual(status, 415)
        status, _headers, ai_data = self.request(
            "POST", "/api/ai/chat", ai_body,
            {**common, "Content-Type": "application/json", "X-CSRF-Token": csrf},
        )
        self.assertEqual(status, 200, ai_data)
        self.assertIn("MOROCCO", json.loads(ai_data)["answer"])

        denied_ai = json.dumps({
            "message": "Analyse Germany",
            "project": "Go to market strategy",
            "sub": "GERMANY",
        })
        status, _headers, _data = self.request(
            "POST", "/api/ai/chat", denied_ai,
            {**common, "Content-Type": "application/json", "X-CSRF-Token": csrf},
        )
        self.assertEqual(status, 403)

        status, _headers, data = self.request("GET", "/api/data", headers=common)
        self.assertEqual(status, 200)
        projects = json.loads(data)["projects"]
        self.assertEqual([project["label"] for project in projects], ["Go to market strategy"])
        self.assertEqual([sub["name"] for sub in projects[0]["subs"]], ["MOROCCO"])

        query = urlencode({"project": "Go to market strategy", "sub": "MOROCCO"})
        status, _headers, _data = self.request("GET", f"/api/backups?{query}", headers=common)
        self.assertEqual(status, 200)
        denied = urlencode({"project": "Go to market strategy", "sub": "GERMANY"})
        status, _headers, _data = self.request("GET", f"/api/backups?{denied}", headers=common)
        self.assertEqual(status, 403)
        traversal = urlencode({
            "project": "Go to market strategy", "sub": "MOROCCO/../../outside"
        })
        status, _headers, _data = self.request(
            "GET", f"/api/backups?{traversal}", headers=common
        )
        self.assertEqual(status, 400)
        status, _headers, _data = self.request("GET", "/api/excel/download", headers=common)
        self.assertEqual(status, 403)

        mutation = json.dumps({"project": "Go to market strategy", "sub": "MOROCCO", "kind": "excel"})
        mutation_headers = {**common, "Content-Type": "application/json"}
        status, _headers, _data = self.request("POST", "/api/backup/create", mutation, mutation_headers)
        self.assertEqual(status, 403)

        cross_site = {**common, "X-CSRF-Token": csrf, "Origin": "https://example.invalid"}
        status, _headers, _data = self.request("POST", "/api/logout", "", cross_site)
        self.assertEqual(status, 403)
        status, headers, _data = self.request(
            "POST", "/api/logout", "", {**common, "X-CSRF-Token": csrf}
        )
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", headers["Set-Cookie"])


if __name__ == "__main__":
    unittest.main()
