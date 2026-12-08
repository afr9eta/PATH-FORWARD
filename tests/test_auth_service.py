from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from pathforward.auth_service import (
    AuthService,
    generate_temporary_password,
    hash_password,
    read_credentials_csv,
    read_users_document,
    write_credentials_csv,
    write_users_document,
)


class AuthServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        seed = base / "bundled_assets" / "auth" / "users.initial.json"
        write_users_document(seed, {
            "users": [
                {
                    "email": "morocco@example.test",
                    "name": "Morocco Owner",
                    "role": "user",
                    "password": hash_password("TemporaryPass!123", iterations=100_000),
                    "scopes": ["MOROCCO", "ROE", "WCA"],
                    "active": True,
                    "must_change_password": False,
                },
                {
                    "email": "admin@example.test",
                    "name": "Business Admin",
                    "role": "admin",
                    "password": hash_password("AdministratorPass!123", iterations=100_000),
                    "scopes": [],
                    "active": True,
                },
            ]
        })
        settings = SimpleNamespace(base_dir=base, platform_dir=base / "platform_data", raw={})
        self.auth = AuthService(settings)
        write_credentials_csv(self.auth.credentials_csv_file, [{
            "Nom": "Morocco Owner",
            "Email": "morocco@example.test",
            "Role": "user",
            "Sous-projets": "MOROCCO | ROE | WCA",
            "Mot de passe temporaire": "TemporaryPass!123",
            "Statut": "A_TRANSMETTRE",
            "Date generation": "2026-07-17T08:00:00+00:00",
            "Date utilisation": "",
            "Instruction": "Changer obligatoirement a la prochaine connexion",
        }])

    def tearDown(self):
        self.temp.cleanup()

    def test_bootstrap_forces_initial_password_change(self):
        users = self.auth.all_users()
        owner = next(user for user in users if user["role"] == "user")
        self.assertTrue(owner["must_change_password"])
        self.assertNotIn("password", owner)

    def test_scope_access_and_data_filtering(self):
        owner = next(user for user in self.auth._users if user["role"] == "user")
        admin = next(user for user in self.auth._users if user["role"] == "admin")
        self.assertTrue(self.auth.can_access(owner, "Go to market strategy", "MOROCCO"))
        self.assertTrue(self.auth.can_access(owner, "Go to market strategy", "ROE"))
        self.assertFalse(self.auth.can_access(owner, "Go to market strategy", "GERMANY"))
        self.assertFalse(self.auth.can_access(owner, "All", "All"))
        self.assertTrue(self.auth.can_access(admin, "All", "All"))

        data = {
            "ok": True,
            "projects": [
                {"label": "Go to market strategy", "subs": [
                    {"name": "MOROCCO"}, {"name": "GERMANY"}, {"name": "ROE"}
                ]},
                {"label": "All", "subs": [{"name": "All"}]},
            ],
        }
        filtered = self.auth.filter_data(owner, data)
        self.assertEqual([project["label"] for project in filtered["projects"]], ["Go to market strategy"])
        self.assertEqual(
            [sub["name"] for sub in filtered["projects"][0]["subs"]],
            ["MOROCCO", "ROE"],
        )

    def test_known_scope_alias_is_safe(self):
        france_owner = {
            "role": "user",
            "scopes": [{"project": "Win in France", "sub": "FRANCE JD"}],
        }
        self.assertTrue(self.auth.can_access(
            france_owner, "Win in France", "France-Jacob Delafon"
        ))
        self.assertFalse(self.auth.can_access(france_owner, "Win in France", "France-Sanijura"))

    def test_login_csrf_password_change_and_session_revocation(self):
        token, user, error = self.auth.login(
            "morocco@example.test", "TemporaryPass!123",
            client_key="127.0.0.1", user_agent="unit-test",
        )
        self.assertTrue(token)
        self.assertIsNotNone(user)
        self.assertEqual(error, "")
        csrf_before = self.auth.csrf_token(token)
        self.assertTrue(self.auth.validate_csrf(token, csrf_before))

        changed = self.auth.change_password(
            token, "TemporaryPass!123", "NewPersonalPass!456",
            client_key="127.0.0.1", user_agent="unit-test",
        )
        self.assertFalse(changed["must_change_password"])
        self.assertNotEqual(csrf_before, self.auth.csrf_token(token))
        self.assertIsNotNone(self.auth.session_user(token, user_agent="unit-test"))
        credential = read_credentials_csv(self.auth.credentials_csv_file)[0]
        self.assertEqual(credential["Mot de passe temporaire"], "")
        self.assertEqual(credential["Statut"], "UTILISE")

        document = read_users_document(self.auth.users_file)
        account = next(item for item in document["users"] if item["email"] == "morocco@example.test")
        account["password"] = hash_password("AdminResetPass!789", iterations=100_000)
        write_users_document(self.auth.users_file, document)
        self.assertIsNone(self.auth.session_user(token, user_agent="unit-test"))

    def test_direct_reset_consumes_only_current_temporary_password(self):
        changed = self.auth.reset_with_temporary_password(
            "morocco@example.test",
            "TemporaryPass!123",
            "DirectPersonalPass!456",
            client_key="203.0.113.8",
        )
        self.assertFalse(changed["must_change_password"])
        credential = read_credentials_csv(self.auth.credentials_csv_file)[0]
        self.assertEqual(credential["Mot de passe temporaire"], "")
        self.assertEqual(credential["Statut"], "UTILISE")
        with self.assertRaisesRegex(ValueError, "incorrect"):
            self.auth.reset_with_temporary_password(
                "morocco@example.test",
                "TemporaryPass!123",
                "AnotherPersonalPass!789",
                client_key="203.0.113.8",
            )
        token, user, error = self.auth.login(
            "morocco@example.test", "DirectPersonalPass!456",
            client_key="203.0.113.8", user_agent="unit-test",
        )
        self.assertTrue(token)
        self.assertIsNotNone(user)
        self.assertEqual(error, "")

    def test_rate_limit_blocks_repeated_failures(self):
        for _ in range(5):
            token, _user, _error = self.auth.login(
                "morocco@example.test", "wrong-password",
                client_key="192.0.2.10", user_agent="unit-test",
            )
            self.assertFalse(token)
        _token, _user, error = self.auth.login(
            "morocco@example.test", "TemporaryPass!123",
            client_key="192.0.2.10", user_agent="unit-test",
        )
        self.assertIn("Trop de tentatives", error)

    def test_temporary_password_and_forgot_request(self):
        password = generate_temporary_password("morocco@example.test")
        self.assertGreaterEqual(len(password), 16)
        self.assertNotIn("morocco", password.casefold())

        self.auth.request_password_reset(
            "morocco@example.test", client_key="198.51.100.10"
        )
        self.auth.request_password_reset(
            "morocco@example.test", client_key="198.51.100.10"
        )
        self.auth.request_password_reset(
            "unknown@example.test", client_key="198.51.100.10"
        )
        request_file = self.auth.password_reset_requests_file
        document = __import__("json").loads(request_file.read_text(encoding="utf-8"))
        pending = [item for item in document["requests"] if item["status"] == "pending"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["email"], "morocco@example.test")
        self.assertEqual(pending[0]["request_count"], 2)
        self.assertEqual(self.auth.pending_password_reset_count(), 1)


if __name__ == "__main__":
    unittest.main()
