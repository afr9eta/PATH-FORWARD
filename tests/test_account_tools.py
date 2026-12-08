from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from pathforward.auth_service import (
    hash_password,
    read_users_document,
    verify_password,
    write_private_json,
    write_credentials_csv,
    write_users_document,
)


class AccountToolsTests(unittest.TestCase):
    def test_program_08_processes_a_pending_password_request(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            users_file = base / "auth" / "users.json"
            original_hash = hash_password(
                "PreviousPersonalPassword!123", iterations=100_000
            )
            write_users_document(users_file, {"users": [{
                "email": "forgotten@example.test",
                "name": "Forgotten Password Owner",
                "role": "user",
                "password": original_hash,
                "scopes": ["MOROCCO"],
                "active": True,
                "must_change_password": False,
            }]})
            requests_file = users_file.parent / "password_reset_requests.json"
            write_private_json(requests_file, {"requests": [{
                "id": "request-test-1",
                "email": "forgotten@example.test",
                "requested_at": "2026-07-17T09:00:00+00:00",
                "last_requested_at": "2026-07-17T09:00:00+00:00",
                "request_count": 1,
                "status": "pending",
            }]})
            root = Path(__file__).resolve().parents[1]
            env = os.environ.copy()
            env.update({"PF_USERS": str(users_file), "PF_NO_OPEN": "1"})
            result = subprocess.run(
                [sys.executable, "gerer_comptes.py", "demandes-oublis"],
                cwd=root,
                env=env,
                input="1\n",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=30,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("1 demande(s) en attente", result.stdout)
            self.assertIn("forgotten@example.test", result.stdout)

            request = json.loads(
                requests_file.read_text(encoding="utf-8-sig")
            )["requests"][0]
            self.assertEqual(request["status"], "resolved")
            changed = read_users_document(users_file)["users"][0]
            self.assertTrue(changed["must_change_password"])
            self.assertNotEqual(changed["password"], original_hash)
            with (users_file.parent / "identifiants_utilisateurs.csv").open(
                "r", encoding="utf-8-sig", newline=""
            ) as stream:
                row = next(csv.DictReader(stream, delimiter=";"))
            temporary_password = row["Mot de passe temporaire"]
            self.assertTrue(temporary_password)
            self.assertTrue(verify_password(temporary_password, changed["password"]))

    @unittest.skip("Requires private administrator provisioning assets, excluded from portfolio copy")
    def test_superadmin_repair_resets_only_superadmins_to_shared_code(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = Path(__file__).resolve().parents[1]
            seed = read_users_document(
                root / "bundled_assets" / "auth" / "users.initial.json"
            )
            references = seed["users"][:2]
            regular_hash = hash_password(
                "RegularPersonalPassword!789", iterations=100_000
            )
            users = []
            rows = []
            for index, reference in enumerate(references):
                email = f"legacy-admin-{index + 1}@example.test"
                users.append({
                    "email": email,
                    "name": reference["name"],
                    "role": "superadmin",
                    "password": hash_password(
                        f"OldAdminPersonalPassword!{index + 1}23",
                        iterations=100_000,
                    ),
                    "scopes": [],
                    "active": True,
                    "must_change_password": False,
                })
                rows.append({
                    "Nom": reference["name"],
                    "Email": email,
                    "Role": "superadmin",
                    "Sous-projets": "tous les projets",
                    "Mot de passe temporaire": "",
                    "Statut": "UTILISE",
                })
            users.append({
                "email": "regular@example.test",
                "name": "Regular Owner",
                "role": "user",
                "password": regular_hash,
                "scopes": ["MOROCCO"],
                "active": True,
                "must_change_password": False,
            })
            rows.append({
                "Nom": "Regular Owner",
                "Email": "regular@example.test",
                "Role": "user",
                "Sous-projets": "MOROCCO",
                "Mot de passe temporaire": "",
                "Statut": "UTILISE",
            })
            users_file = base / "auth" / "users.json"
            write_users_document(users_file, {"users": users})
            write_credentials_csv(
                users_file.parent / "identifiants_utilisateurs.csv", rows
            )
            env = os.environ.copy()
            env.update({"PF_USERS": str(users_file), "PF_NO_OPEN": "1"})
            result = subprocess.run(
                [sys.executable, "gerer_comptes.py", "reparer-superadmins"],
                cwd=root,
                env=env,
                input="REPARER\n",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=30,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("utilisent maintenant le code commun", result.stdout)
            with (users_file.parent / "identifiants_utilisateurs.csv").open(
                "r", encoding="utf-8-sig", newline=""
            ) as stream:
                final_rows = list(csv.DictReader(stream, delimiter=";"))
            admin_rows = [
                row for row in final_rows if row["Role"] == "superadmin"
            ]
            self.assertEqual(len(admin_rows), 2)
            self.assertEqual(
                len({row["Mot de passe temporaire"] for row in admin_rows}), 1
            )
            common_code = admin_rows[0]["Mot de passe temporaire"]
            self.assertTrue(common_code)
            document = read_users_document(users_file)
            admins = [
                user for user in document["users"]
                if user["role"] == "superadmin"
            ]
            self.assertEqual(
                [user["email"] for user in admins],
                [reference["email"] for reference in references],
            )
            for admin in admins:
                self.assertTrue(verify_password(common_code, admin["password"]))
                self.assertTrue(admin["must_change_password"])
            regular = next(
                user for user in document["users"] if user["role"] == "user"
            )
            self.assertEqual(regular["password"], regular_hash)

    @unittest.skip("Requires private administrator provisioning assets, excluded from portfolio copy")
    def test_seed_email_sync_updates_existing_json_and_csv_without_password_change(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = Path(__file__).resolve().parents[1]
            seed = read_users_document(
                root / "bundled_assets" / "auth" / "users.initial.json"
            )
            references = seed["users"][:2]
            users_file = base / "auth" / "users.json"
            original_hashes = [
                hash_password("FirstUnchangedPassword!123", iterations=100_000),
                hash_password("SecondUnchangedPassword!456", iterations=100_000),
            ]
            current_users = []
            rows = []
            for index, reference in enumerate(references):
                old_email = f"old-address-{index + 1}@example.test"
                current_users.append({
                    "email": old_email,
                    "name": reference["name"],
                    "role": reference["role"],
                    "password": original_hashes[index],
                    "scopes": reference.get("scopes", []),
                    "active": True,
                    "must_change_password": False,
                })
                rows.append({
                    "Nom": reference["name"],
                    "Email": old_email,
                    "Role": reference["role"],
                    "Sous-projets": "",
                    "Mot de passe temporaire": "",
                    "Statut": "ACTIF",
                })
            write_users_document(users_file, {"users": current_users})
            write_credentials_csv(
                users_file.parent / "identifiants_utilisateurs.csv", rows
            )
            env = os.environ.copy()
            env.update({"PF_USERS": str(users_file), "PF_NO_OPEN": "1"})
            result = subprocess.run(
                [sys.executable, "gerer_comptes.py", "synchroniser-emails"],
                cwd=root,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=30,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            changed = read_users_document(users_file)["users"]
            self.assertEqual(
                [user["email"] for user in changed],
                [reference["email"] for reference in references],
            )
            self.assertEqual(
                [user["password"] for user in changed], original_hashes
            )
            with (users_file.parent / "identifiants_utilisateurs.csv").open(
                "r", encoding="utf-8-sig", newline=""
            ) as stream:
                csv_rows = list(csv.DictReader(stream, delimiter=";"))
            self.assertEqual(
                [row["Email"] for row in csv_rows],
                [reference["email"] for reference in references],
            )

    @unittest.skip("Requires private administrator provisioning assets, excluded from portfolio copy")
    def test_two_independent_devices_generate_the_same_initial_codes(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = Path(__file__).resolve().parents[1]
            document = {"users": [
                {
                    "email": "first-owner@example.test",
                    "name": "First Owner",
                    "role": "user",
                    "password": hash_password("PreviousFirstPassword!123", iterations=100_000),
                    "scopes": ["MOROCCO"],
                    "active": True,
                },
                {
                    "email": "second-owner@example.test",
                    "name": "Second Owner",
                    "role": "user",
                    "password": hash_password("PreviousSecondPassword!123", iterations=100_000),
                    "scopes": ["BENELUX"],
                    "active": True,
                },
            ]}
            generated: list[dict[str, str]] = []
            user_documents: list[dict] = []
            for device in ("device_a", "device_b"):
                users_file = base / device / "auth" / "users.json"
                write_users_document(users_file, document)
                env = os.environ.copy()
                env.update({"PF_USERS": str(users_file), "PF_NO_OPEN": "1"})
                result = subprocess.run(
                    [sys.executable, "gerer_comptes.py", "liste-initiale"],
                    cwd=root,
                    env=env,
                    input="GENERER\n",
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout)
                with (users_file.parent / "identifiants_utilisateurs.csv").open(
                    "r", encoding="utf-8-sig", newline=""
                ) as stream:
                    rows = list(csv.DictReader(stream, delimiter=";"))
                generated.append({
                    row["Email"]: row["Mot de passe temporaire"] for row in rows
                })
                user_documents.append(read_users_document(users_file))

            self.assertEqual(generated[0], generated[1])
            self.assertEqual(len(set(generated[0].values())), 1)
            for device_index, users in enumerate(user_documents):
                for user in users["users"]:
                    password = generated[device_index][user["email"]]
                    self.assertTrue(verify_password(password, user["password"]))

    @unittest.skip("Requires private administrator provisioning assets, excluded from portfolio copy")
    def test_old_different_device_codes_are_migrated_to_one_common_code(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = Path(__file__).resolve().parents[1]
            generated_codes: list[str] = []
            for index, old_code in enumerate(
                ("OldDeviceOneCode!123", "OldDeviceTwoCode!456"), start=1
            ):
                users_file = base / f"old_device_{index}" / "auth" / "users.json"
                write_users_document(users_file, {"users": [{
                    "email": "shared-owner@example.test",
                    "name": "Shared Owner",
                    "role": "user",
                    "password": hash_password(old_code, iterations=100_000),
                    "scopes": ["MOROCCO"],
                    "active": True,
                    "must_change_password": True,
                }]})
                write_credentials_csv(
                    users_file.parent / "identifiants_utilisateurs.csv",
                    [{
                        "Nom": "Shared Owner",
                        "Email": "shared-owner@example.test",
                        "Role": "user",
                        "Sous-projets": "MOROCCO",
                        "Mot de passe temporaire": old_code,
                        "Statut": "A_TRANSMETTRE",
                    }],
                )
                env = os.environ.copy()
                env.update({"PF_USERS": str(users_file), "PF_NO_OPEN": "1"})
                migrated = subprocess.run(
                    [sys.executable, "gerer_comptes.py", "liste-initiale"],
                    cwd=root,
                    env=env,
                    input="",
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(migrated.returncode, 0, migrated.stdout)
                self.assertIn("Harmonisation terminee", migrated.stdout)
                with (users_file.parent / "identifiants_utilisateurs.csv").open(
                    "r", encoding="utf-8-sig", newline=""
                ) as stream:
                    row = next(csv.DictReader(stream, delimiter=";"))
                generated_codes.append(row["Mot de passe temporaire"])
                account = read_users_document(users_file)["users"][0]
                self.assertTrue(verify_password(row["Mot de passe temporaire"], account["password"]))
                self.assertNotEqual(row["Mot de passe temporaire"], old_code)

            self.assertEqual(generated_codes[0], generated_codes[1])

    @unittest.skip("Requires private administrator provisioning assets, excluded from portfolio copy")
    def test_initial_credentials_csv_matches_new_hashes(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            users_file = base / "auth" / "users.json"
            old_active = hash_password("FormerActivePass!123", iterations=100_000)
            old_inactive = hash_password("FormerInactivePass!123", iterations=100_000)
            write_users_document(users_file, {"users": [
                {
                    "email": "active@example.test",
                    "name": "Active User",
                    "role": "user",
                    "password": old_active,
                    "scopes": ["MOROCCO"],
                    "active": True,
                },
                {
                    "email": "inactive@example.test",
                    "name": "Inactive User",
                    "role": "user",
                    "password": old_inactive,
                    "scopes": ["GERMANY"],
                    "active": False,
                },
            ]})
            root = Path(__file__).resolve().parents[1]
            env = os.environ.copy()
            env["PF_USERS"] = str(users_file)
            env["PF_NO_OPEN"] = "1"
            result = subprocess.run(
                [sys.executable, "gerer_comptes.py", "liste-initiale"],
                cwd=root,
                env=env,
                input="GENERER\n",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=30,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            credentials_file = users_file.parent / "identifiants_utilisateurs.csv"
            self.assertTrue(credentials_file.exists())
            with credentials_file.open("r", encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream, delimiter=";"))
            self.assertEqual(len(rows), 2)
            active_row = next(row for row in rows if row["Email"] == "active@example.test")
            inactive_row = next(row for row in rows if row["Email"] == "inactive@example.test")
            self.assertEqual(active_row["Statut"], "A_TRANSMETTRE")
            self.assertEqual(inactive_row["Statut"], "DESACTIVE")
            self.assertEqual(inactive_row["Mot de passe temporaire"], "")
            document = read_users_document(users_file)
            active = next(user for user in document["users"] if user["email"] == "active@example.test")
            inactive = next(user for user in document["users"] if user["email"] == "inactive@example.test")
            self.assertTrue(verify_password(active_row["Mot de passe temporaire"], active["password"]))
            self.assertTrue(active["must_change_password"])
            self.assertEqual(inactive["password"], old_inactive)

            previous_password = active_row["Mot de passe temporaire"]
            second = subprocess.run(
                [sys.executable, "gerer_comptes.py", "liste-initiale"],
                cwd=root,
                env=env,
                input="",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=30,
                check=False,
            )
            self.assertEqual(second.returncode, 0, second.stdout)
            self.assertEqual(len(list(users_file.parent.glob("identifiants_utilisateurs*.csv"))), 1)
            with credentials_file.open("r", encoding="utf-8-sig", newline="") as stream:
                second_rows = list(csv.DictReader(stream, delimiter=";"))
            second_active = next(row for row in second_rows if row["Email"] == "active@example.test")
            second_document = read_users_document(users_file)
            second_user = next(user for user in second_document["users"] if user["email"] == "active@example.test")
            self.assertEqual(second_active["Mot de passe temporaire"], previous_password)
            self.assertTrue(verify_password(previous_password, second_user["password"]))
            self.assertIn("Aucun mot de passe n'a ete modifie", second.stdout)

    def test_portable_export_import_keeps_exact_password_hashes(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source_users = base / "source" / "users.json"
            target_users = base / "target" / "users.json"
            archive = base / "PathForward_Auth_Portable.zip"
            password = "SamePortablePassword!456"
            password_hash = hash_password(password, iterations=100_000)
            write_users_document(source_users, {"users": [{
                "email": "portable@example.test",
                "name": "Portable User",
                "role": "user",
                "password": password_hash,
                "scopes": ["MOROCCO"],
                "active": True,
                "must_change_password": False,
            }]})
            write_users_document(target_users, {"users": [{
                "email": "old-device@example.test",
                "name": "Old Device",
                "role": "admin",
                "password": hash_password("OldDevicePassword!789", iterations=100_000),
                "scopes": [],
                "active": True,
            }]})
            write_credentials_csv(target_users.parent / "identifiants_utilisateurs.csv", [{
                "Nom": "Old Device",
                "Email": "old-device@example.test",
                "Role": "admin",
                "Sous-projets": "tous les projets",
                "Mot de passe temporaire": "DoNotImportThisPassword!123",
                "Statut": "A_TRANSMETTRE",
            }])

            root = Path(__file__).resolve().parents[1]
            source_env = os.environ.copy()
            source_env.update({
                "PF_USERS": str(source_users),
                "PF_AUTH_PORTABLE_FILE": str(archive),
                "PF_NO_OPEN": "1",
            })
            exported = subprocess.run(
                [sys.executable, "gerer_comptes.py", "exporter-auth"],
                cwd=root,
                env=source_env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=30,
                check=False,
            )
            self.assertEqual(exported.returncode, 0, exported.stdout)
            self.assertTrue(archive.exists())
            with zipfile.ZipFile(archive) as portable:
                self.assertEqual(set(portable.namelist()), {"users.json", "manifest.json"})
                manifest = json.loads(portable.read("manifest.json"))
                payload = json.loads(portable.read("users.json"))
            self.assertFalse(manifest["contains_plaintext_passwords"])
            self.assertEqual(payload["users"][0]["password"], password_hash)
            self.assertNotIn("identifiants_utilisateurs.csv", portable.namelist())

            target_env = os.environ.copy()
            target_env.update({
                "PF_USERS": str(target_users),
                "PF_AUTH_PORTABLE_FILE": str(archive),
                "PF_NO_OPEN": "1",
            })
            imported = subprocess.run(
                [sys.executable, "gerer_comptes.py", "importer-auth"],
                cwd=root,
                env=target_env,
                input="IMPORTER\n",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=30,
                check=False,
            )
            self.assertEqual(imported.returncode, 0, imported.stdout)
            target_document = read_users_document(target_users)
            imported_user = target_document["users"][0]
            self.assertEqual(imported_user["password"], password_hash)
            self.assertTrue(verify_password(password, imported_user["password"]))
            backup_dir = target_users.parent / "_deleted_backup"
            self.assertTrue(list(backup_dir.glob("users_*.json")))
            self.assertTrue(list(backup_dir.glob("identifiants_utilisateurs_*.csv")))
            self.assertFalse((target_users.parent / "identifiants_utilisateurs.csv").exists())

    def test_email_change_preserves_password_and_updates_csv(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            users_file = base / "auth" / "users.json"
            password_hash = hash_password("UnchangedPassword!456", iterations=100_000)
            write_users_document(users_file, {"users": [{
                "email": "old-address@example.test",
                "name": "Address Owner",
                "role": "user",
                "password": password_hash,
                "scopes": ["BENELUX"],
                "active": True,
            }]})
            write_credentials_csv(users_file.parent / "identifiants_utilisateurs.csv", [{
                "Nom": "Address Owner",
                "Email": "old-address@example.test",
                "Role": "user",
                "Sous-projets": "BENELUX",
                "Mot de passe temporaire": "",
                "Statut": "ACTIF",
            }])
            root = Path(__file__).resolve().parents[1]
            env = os.environ.copy()
            env.update({"PF_USERS": str(users_file), "PF_NO_OPEN": "1"})
            result = subprocess.run(
                [sys.executable, "gerer_comptes.py", "email"],
                cwd=root,
                env=env,
                input="old-address@example.test\nnew-address@example.test\n",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=30,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            changed = read_users_document(users_file)["users"][0]
            self.assertEqual(changed["email"], "new-address@example.test")
            self.assertEqual(changed["password"], password_hash)
            with (users_file.parent / "identifiants_utilisateurs.csv").open(
                "r", encoding="utf-8-sig", newline=""
            ) as stream:
                row = next(csv.DictReader(stream, delimiter=";"))
            self.assertEqual(row["Email"], "new-address@example.test")


if __name__ == "__main__":
    unittest.main()
