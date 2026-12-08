"""Administration locale des comptes Path Forward.

Commandes :
  python gerer_comptes.py lister
  python gerer_comptes.py verifier
  python gerer_comptes.py ajouter
  python gerer_comptes.py motdepasse
  python gerer_comptes.py liste-initiale
  python gerer_comptes.py demandes-oublis
  python gerer_comptes.py ouvrir-liste
  python gerer_comptes.py email
  python gerer_comptes.py synchroniser-emails
  python gerer_comptes.py reparer-superadmins
  python gerer_comptes.py exporter-auth
  python gerer_comptes.py importer-auth
  python gerer_comptes.py acces
  python gerer_comptes.py role
  python gerer_comptes.py activer
  python gerer_comptes.py desactiver

Les mots de passe sont saisis de facon invisible et enregistres uniquement sous
forme d'empreinte. Le fichier utilise est le meme que celui du serveur :
``platform_data/auth/users.json`` ou la valeur portable de ``PF_USERS``.
"""

from __future__ import annotations

import csv
import json
import getpass
import hashlib
import hmac
import os
import shutil
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pathforward.auth_service import (  # noqa: E402
    KNOWN_ROLES,
    MIN_PASSWORD_LENGTH,
    AuthService,
    clean_scopes,
    generate_temporary_password,
    hash_password,
    read_credentials_csv,
    read_users_document,
    validate_new_password,
    write_private_json,
    write_credentials_csv,
    write_users_document,
)
from pathforward.config import SUBSCOPE_PROJECT_OVERRIDE, load_settings  # noqa: E402
from pathforward.utils import open_file, slug  # noqa: E402


AUTH = AuthService(load_settings())
USERS_FILE = AUTH.users_file
APP_DIR = Path(__file__).resolve().parent
PORTABLE_AUTH_ARCHIVE_NAME = "PathForward_Auth_Portable.zip"
PORTABLE_AUTH_FORMAT = "pathforward-auth-portable"
PORTABLE_AUTH_VERSION = 1
PORTABLE_USERS_MEMBER = "users.json"
PORTABLE_MANIFEST_MEMBER = "manifest.json"
MAX_PORTABLE_ARCHIVE_BYTES = 10 * 1024 * 1024
MAX_PORTABLE_MEMBER_BYTES = 5 * 1024 * 1024
INITIAL_PASSWORD_SEED_FILE = (
    APP_DIR / "bundled_assets" / "auth" / "initial_password_seed.txt"
)
INITIAL_USERS_FILE = APP_DIR / "bundled_assets" / "auth" / "users.initial.json"
INITIAL_PASSWORD_DERIVATION_VERSION = "path-forward-shared-initial-v1"
INITIAL_CREDENTIALS_STATE_KEY = "_initial_credentials_fixed"


def _load_initial_password_seed() -> bytes:
    """Charge la graine privée stable livrée dans le paquet administrateur."""
    try:
        raw = INITIAL_PASSWORD_SEED_FILE.read_text(encoding="ascii").strip()
        seed = bytes.fromhex(raw)
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            "La graine des codes initiaux est absente ou invalide. "
            "Reinstallez le paquet Path Forward complet."
        ) from exc
    if len(seed) != 32:
        raise RuntimeError(
            "La graine des codes initiaux est invalide. "
            "Reinstallez le paquet Path Forward complet."
        )
    return seed


def shared_initial_password(seed: bytes, length: int = 18) -> str:
    """Retourne un unique code initial commun à tous les comptes et appareils."""
    lower = "abcdefghjkmnpqrstuvwxyz"
    upper = "ABCDEFGHJKMNPQRSTUVWXYZ"
    digits = "23456789"
    symbols = "!#%+-_"
    alphabet = lower + upper + digits + symbols
    size = max(16, int(length))
    if size > 24:
        raise ValueError("Longueur de code initial non prise en charge.")

    for attempt in range(100):
        message = (
            f"{INITIAL_PASSWORD_DERIVATION_VERSION}|shared|{attempt}"
        ).encode("utf-8")
        digest = hmac.new(seed, message, hashlib.sha256).digest()
        chars = [alphabet[digest[index] % len(alphabet)] for index in range(size)]
        positions: list[int] = []
        for category_index, category in enumerate((lower, upper, digits, symbols)):
            position = digest[size + category_index] % size
            while position in positions:
                position = (position + 1) % size
            positions.append(position)
            chars[position] = category[
                digest[size + 4 + category_index] % len(category)
            ]
        password = "".join(chars)
        try:
            validate_new_password(password)
            return password
        except ValueError:
            continue
    raise RuntimeError("Creation du code initial fixe impossible.")


def _initial_credentials_state(seed: bytes) -> dict[str, str]:
    return {
        "derivation_version": INITIAL_PASSWORD_DERIVATION_VERSION,
        "seed_fingerprint": hashlib.sha256(seed).hexdigest()[:16],
        "mode": "shared",
    }


def _initial_credentials_state_matches(data: dict, seed: bytes) -> bool:
    return data.get(INITIAL_CREDENTIALS_STATE_KEY) == _initial_credentials_state(seed)


def charger() -> dict:
    return read_users_document(USERS_FILE)


def sauver(data: dict) -> None:
    write_users_document(USERS_FILE, data)
    print(f"\nComptes enregistres dans {USERS_FILE.parent.name}/{USERS_FILE.name}.")


def trouver(data: dict, login: str) -> dict | None:
    wanted = str(login).strip().casefold()
    if not wanted:
        return None
    exact = [
        user for user in data.get("users", [])
        if isinstance(user, dict) and str(user.get("email", "")).casefold() == wanted
    ]
    if exact:
        return exact[0]
    short = slug(wanted)
    matches = [
        user for user in data.get("users", [])
        if isinstance(user, dict)
        and slug(str(user.get("email", "")).split("@", 1)[0]) == short
    ]
    return matches[0] if len(matches) == 1 else None


def demander_compte(data: dict) -> dict | None:
    login = input("Email ou identifiant du compte : ").strip()
    user = trouver(data, login)
    if not user:
        print("Compte introuvable ou identifiant court ambigu.")
    return user


def demander_motdepasse(identity: str) -> str:
    while True:
        first = getpass.getpass(
            f"Mot de passe ({MIN_PASSWORD_LENGTH} caracteres minimum, saisie invisible) : "
        )
        try:
            validate_new_password(first, identity)
        except ValueError as exc:
            print(f"  -> {exc}")
            continue
        second = getpass.getpass("Confirmer le mot de passe : ")
        if first != second:
            print("  -> Les deux saisies sont differentes.")
            continue
        return first


def decrire_acces(user: dict) -> list[str]:
    role = str(user.get("role", "user"))
    if role in {"admin", "superadmin"}:
        return ["tous les projets"]
    values = []
    for scope in clean_scopes(user.get("scopes")):
        if scope["sub"] == "*":
            values.append(f"{scope['project']} (projet complet)")
        elif scope["project"]:
            values.append(f"{scope['project']} / {scope['sub']}")
        else:
            values.append(scope["sub"])
    return values or ["AUCUN ACCES"]


def lister() -> None:
    data = charger()
    users = [user for user in data.get("users", []) if isinstance(user, dict)]
    print(f"\n{len(users)} compte(s)\n")
    for role in ("superadmin", "admin", "user"):
        group = [user for user in users if str(user.get("role", "user")) == role]
        if not group:
            continue
        print(f"[{role.upper()}]")
        for user in group:
            status = "ACTIF" if user.get("active", True) is not False else "DESACTIVE"
            reset = " - changement requis" if user.get("must_change_password") else ""
            print(f"  {user.get('name', '?')} <{user.get('email', '?')}> [{status}{reset}]")
            for scope in decrire_acces(user):
                print(f"    -> {scope}")
        print()


def cartes_reelles() -> dict[str, tuple[str, str]] | None:
    try:
        from pathforward.excel_service import ExcelService
        data = ExcelService(load_settings()).load(force=True)
    except Exception as exc:
        print(f"Lecture Excel impossible : {exc}")
        return None
    if not data.get("ok"):
        print(f"Lecture Excel impossible : {data.get('error', '')}")
        return None
    cards: dict[str, tuple[str, str]] = {}
    for project in data.get("projects", []):
        label = str(project.get("label", ""))
        for sub in project.get("subs", []):
            name = str(sub.get("name", ""))
            cards[slug(name)] = (label, name)
    return cards


def verifier() -> None:
    data = charger()
    cards = cartes_reelles()
    if cards is None:
        return
    problems: list[str] = []
    covered: set[str] = set()
    for user in data.get("users", []):
        if not isinstance(user, dict) or user.get("role") in {"admin", "superadmin"}:
            continue
        for scope in clean_scopes(user.get("scopes")):
            if scope["sub"] == "*":
                continue
            key = slug(scope["sub"])
            if key in cards:
                covered.add(key)
            else:
                problems.append(f"{user.get('name', '?')} : sous-projet inconnu « {scope['sub']} »")
    if problems:
        print("\nProblemes :")
        for problem in problems:
            print(f"  [!] {problem}")
    else:
        print("\n[OK] Tous les acces correspondent aux cartes Excel.")
    missing = [f"{project} / {sub}" for key, (project, sub) in cards.items() if key not in covered and key != "all"]
    if missing:
        print("\nSous-projets sans utilisateur dedie :")
        for item in sorted(missing):
            print(f"  - {item}")


def demander_scopes() -> list[dict[str, str]]:
    cards = cartes_reelles()
    if cards:
        print("\nSous-projets disponibles :")
        for project, sub in sorted(cards.values()):
            print(f"  - {project} / {sub}")
    print("\nSaisissez un sous-projet par ligne. Ligne vide = termine.")
    scopes: list[dict[str, str]] = []
    while True:
        value = input("Sous-projet : ").strip()
        if not value:
            break
        key = slug(value)
        if cards and key in cards:
            project, canonical = cards[key]
        else:
            canonical = value
            project = str(SUBSCOPE_PROJECT_OVERRIDE.get(key, ""))
            print("  [!] Nom absent de l'Excel actuel ; acces ajoute avec prudence.")
        scopes.append({"project": project, "sub": canonical})
    return clean_scopes(scopes)


def ajouter() -> None:
    data = charger()
    email = input("Email professionnel : ").strip()
    if not email or "@" not in email:
        print("Email professionnel invalide.")
        return
    if trouver(data, email):
        print("Ce compte existe deja.")
        return
    name = input("Nom affiche : ").strip() or email.split("@", 1)[0]
    role = input("Role [user/admin/superadmin] (defaut user) : ").strip().casefold() or "user"
    if role not in KNOWN_ROLES:
        print("Role invalide.")
        return
    scopes = demander_scopes() if role == "user" else []
    password = demander_motdepasse(email)
    new_user = {
        "email": email,
        "name": name,
        "role": role,
        "password": hash_password(password),
        "scopes": scopes,
        "active": True,
        "must_change_password": True,
    }
    data.setdefault("users", []).append(new_user)
    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _sauver_avec_csv(data, _rows_upsert(_credential_row(
        new_user, password, "A_TRANSMETTRE", generated_at
    )))


def motdepasse() -> None:
    data = charger()
    user = demander_compte(data)
    if not user:
        return
    password = demander_motdepasse(str(user.get("email", "")))
    user["password"] = hash_password(password)
    user["must_change_password"] = True
    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    user["password_changed_at"] = generated_at
    _sauver_avec_csv(data, _rows_upsert(_credential_row(
        user, password, "A_TRANSMETTRE", generated_at
    )))


def _scopes_csv(user: dict) -> str:
    return " | ".join(decrire_acces(user))


def _credential_row(
    user: dict,
    temporary_password: str = "",
    status: str = "",
    generated_at: str = "",
    used_at: str = "",
) -> dict[str, str]:
    return {
        "Nom": str(user.get("name", "")),
        "Email": str(user.get("email", "")),
        "Role": str(user.get("role", "user")),
        "Sous-projets": _scopes_csv(user),
        "Mot de passe temporaire": temporary_password,
        "Statut": status,
        "Date generation": generated_at,
        "Date utilisation": used_at,
        "Instruction": (
            "Changer obligatoirement a la prochaine connexion"
            if temporary_password else "Aucun mot de passe temporaire actif"
        ),
    }


def _rows_upsert(row: dict[str, str]) -> list[dict[str, str]]:
    rows = read_credentials_csv(AUTH.credentials_csv_file)
    email = str(row.get("Email", "")).strip().casefold()
    replaced = False
    for index, current in enumerate(rows):
        if str(current.get("Email", "")).strip().casefold() == email:
            rows[index] = {**current, **row}
            replaced = True
            break
    if not replaced:
        rows.append(row)
    rows.sort(key=lambda item: (str(item.get("Role", "")), str(item.get("Nom", "")).casefold()))
    return rows


def _rows_refresh_user(user: dict, active: bool | None = None) -> list[dict[str, str]]:
    rows = read_credentials_csv(AUTH.credentials_csv_file)
    email = str(user.get("email", "")).strip().casefold()
    current = next(
        (row for row in rows if str(row.get("Email", "")).strip().casefold() == email),
        None,
    )
    if current is None:
        current = _credential_row(
            user,
            status="DESACTIVE" if active is False else "ACTIF",
        )
        rows.append(current)
    current["Nom"] = str(user.get("name", ""))
    current["Role"] = str(user.get("role", "user"))
    current["Sous-projets"] = _scopes_csv(user)
    if active is False:
        current["Mot de passe temporaire"] = ""
        current["Statut"] = "DESACTIVE"
        current["Instruction"] = "Compte desactive"
    elif active is True and current.get("Statut") == "DESACTIVE":
        current["Statut"] = "ACTIF"
        current["Instruction"] = "Compte actif"
    rows.sort(key=lambda item: (str(item.get("Role", "")), str(item.get("Nom", "")).casefold()))
    return rows


def _sauver_avec_csv(data: dict, rows: list[dict[str, str]]) -> Path:
    target = AUTH.credentials_csv_file
    existed = target.exists()
    previous = read_credentials_csv(target) if existed else []
    write_credentials_csv(target, rows)
    try:
        sauver(data)
    except Exception:
        try:
            if existed:
                write_credentials_csv(target, previous)
            else:
                target.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _ouvrir_export(path: Path) -> None:
    print(f"\nListe unique mise a jour : {path}")
    print("IMPORTANT : gardez ce CSV uniquement sur le poste administrateur et n'envoyez jamais le fichier complet.")
    if os.environ.get("PF_NO_OPEN", "").casefold() in {"1", "true", "yes"}:
        return
    try:
        open_file(path)
    except Exception:
        print("Le CSV n'a pas pu etre ouvert automatiquement ; ouvrez-le manuellement.")


def liste_initiale() -> None:
    """Crée ou migre une fois le code commun, puis ne le modifie plus."""
    data = charger()
    users = [user for user in data.get("users", []) if isinstance(user, dict)]
    active_count = sum(1 for user in users if user.get("active", True) is not False)
    if not active_count:
        print("Aucun compte actif.")
        return
    try:
        initial_seed = _load_initial_password_seed()
    except RuntimeError as exc:
        print(f"Generation impossible : {exc}")
        return

    existing_rows = read_credentials_csv(AUTH.credentials_csv_file)
    if existing_rows and _initial_credentials_state_matches(data, initial_seed):
        print(
            "\nLe code initial commun est deja fixe. Aucun mot de passe "
            "n'a ete modifie ou regenere."
        )
        _ouvrir_export(AUTH.credentials_csv_file)
        return

    expected_state = _initial_credentials_state(initial_seed)
    existing_by_email = {
        str(row.get("Email", "")).strip().casefold(): dict(row)
        for row in existing_rows
        if str(row.get("Email", "")).strip()
    }
    migrating_old_list = bool(existing_rows)
    if migrating_old_list:
        pending_keys = {
            str(user.get("email", "")).strip().casefold()
            for user in users
            if user.get("active", True) is not False
            and (
                bool(user.get("must_change_password", False))
                or bool(existing_by_email.get(
                    str(user.get("email", "")).strip().casefold(), {}
                ).get("Mot de passe temporaire"))
            )
        }
        if pending_keys:
            print(
                "\nAncienne liste detectee : harmonisation automatique unique. "
                "Les codes temporaires encore actifs deviennent un seul code "
                "commun, identique sur tous les PC."
            )
        else:
            data[INITIAL_CREDENTIALS_STATE_KEY] = expected_state
            sauver(data)
            print(
                "Aucun code temporaire actif a migrer. Les mots de passe "
                "personnels restent inchanges."
            )
            _ouvrir_export(AUTH.credentials_csv_file)
            return
    else:
        pending_keys = {
            str(user.get("email", "")).strip().casefold()
            for user in users
            if user.get("active", True) is not False
        }
        print(
            f"\nCette action creera un seul code initial commun pour "
            f"{active_count} compte(s) actif(s). Ce code sera exactement "
            "le meme sur tous les appareils utilisant ce paquet."
        )
        confirmation = input("Tapez GENERER pour continuer : ").strip()
        if confirmation != "GENERER":
            print("Operation annulee.")
            return

    common_password = shared_initial_password(initial_seed)
    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows: list[dict[str, str]] = []
    for user in users:
        email = str(user.get("email", "")).strip()
        email_key = email.casefold()
        if user.get("active", True) is False:
            rows.append(_credential_row(user, status="DESACTIVE"))
            continue
        if email_key in pending_keys:
            user["password"] = hash_password(common_password)
            user["must_change_password"] = True
            user["password_changed_at"] = generated_at
            user["initial_credentials_generated_at"] = generated_at
            rows.append(_credential_row(
                user, common_password, "A_TRANSMETTRE", generated_at
            ))
            continue

        current = existing_by_email.get(email_key)
        if current:
            current["Nom"] = str(user.get("name", ""))
            current["Role"] = str(user.get("role", "user"))
            current["Sous-projets"] = _scopes_csv(user)
            rows.append(current)
        else:
            rows.append(_credential_row(user, status="ACTIF"))

    data[INITIAL_CREDENTIALS_STATE_KEY] = expected_state
    export = _sauver_avec_csv(data, rows)
    if migrating_old_list:
        print("Harmonisation terminee : le code initial est maintenant commun et fixe.")
    _ouvrir_export(export)


def changer_email() -> None:
    """Corrige l'adresse d'un compte sans modifier son mot de passe."""
    data = charger()
    user = demander_compte(data)
    if not user:
        return
    old_email = str(user.get("email", "")).strip()
    new_email = input("Nouvel email professionnel : ").strip()
    if not new_email or "@" not in new_email or len(new_email) > 320:
        print("Email professionnel invalide.")
        return
    if new_email == old_email:
        print("L'adresse est deja correcte. Aucun changement.")
        return
    duplicate = next(
        (
            item for item in data.get("users", [])
            if isinstance(item, dict)
            and item is not user
            and str(item.get("email", "")).strip().casefold() == new_email.casefold()
        ),
        None,
    )
    if duplicate:
        print("Cette adresse est deja utilisee par un autre compte.")
        return

    user["email"] = new_email
    user["email_changed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    sauver(data)

    csv_path = AUTH.credentials_csv_file
    if csv_path.exists():
        try:
            rows = read_credentials_csv(csv_path)
            for row in rows:
                if str(row.get("Email", "")).strip().casefold() == old_email.casefold():
                    row["Email"] = new_email
                    row["Nom"] = str(user.get("name", ""))
                    row["Role"] = str(user.get("role", "user"))
                    row["Sous-projets"] = _scopes_csv(user)
            write_credentials_csv(csv_path, rows)
        except (OSError, ValueError, csv.Error) as exc:
            print(f"[!] Le compte est corrige, mais le CSV ouvert n'a pas pu etre mis a jour : {exc}")

    requests_path = AUTH.password_reset_requests_file
    if requests_path.exists():
        try:
            requests = _charger_demandes()
            changed = False
            for item in requests.get("requests", []):
                if (
                    isinstance(item, dict)
                    and str(item.get("email", "")).strip().casefold() == old_email.casefold()
                ):
                    item["email"] = new_email
                    changed = True
            if changed:
                write_private_json(requests_path, requests)
        except (OSError, ValueError, json.JSONDecodeError):
            print("[!] Les anciennes demandes de mot de passe n'ont pas pu etre migrees.")
    print("Adresse du compte corrigee. Le mot de passe et les acces sont inchanges.")


def synchroniser_emails_initiaux() -> None:
    """Aligne les e-mails existants sur la liste initiale, sans toucher aux mots de passe."""
    try:
        reference = read_users_document(INITIAL_USERS_FILE)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Synchronisation impossible : liste initiale illisible ({exc}).")
        return

    desired_by_name = {
        slug(str(user.get("name", ""))): str(user.get("email", "")).strip()
        for user in reference.get("users", [])
        if isinstance(user, dict)
        and str(user.get("name", "")).strip()
        and str(user.get("email", "")).strip()
    }
    data = charger()
    users = [user for user in data.get("users", []) if isinstance(user, dict)]
    rows = read_credentials_csv(AUTH.credentials_csv_file)
    renames: list[tuple[str, str]] = []

    for user in users:
        desired = desired_by_name.get(slug(str(user.get("name", ""))), "")
        old_email = str(user.get("email", "")).strip()
        if not desired or desired == old_email:
            continue
        conflict = any(
            other is not user
            and str(other.get("email", "")).strip().casefold() == desired.casefold()
            for other in users
        )
        if conflict:
            print("[!] Une correction a ete ignoree car l'adresse est deja utilisee.")
            continue
        user["email"] = desired
        user["email_changed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        renames.append((old_email, desired))

    if not renames:
        print("Les adresses des comptes sont deja correctes.")
        return

    for old_email, desired in renames:
        for row in rows:
            if str(row.get("Email", "")).strip().casefold() == old_email.casefold():
                row["Email"] = desired

    if AUTH.credentials_csv_file.exists():
        _sauver_avec_csv(data, rows)
    else:
        sauver(data)

    requests_path = AUTH.password_reset_requests_file
    if requests_path.exists():
        try:
            requests = _charger_demandes()
            changed = False
            for item in requests.get("requests", []):
                if not isinstance(item, dict):
                    continue
                current = str(item.get("email", "")).strip()
                replacement = next(
                    (
                        desired for old_email, desired in renames
                        if current.casefold() == old_email.casefold()
                    ),
                    "",
                )
                if replacement:
                    item["email"] = replacement
                    changed = True
            if changed:
                write_private_json(requests_path, requests)
        except (OSError, ValueError, json.JSONDecodeError):
            print("[!] Les anciennes demandes de mot de passe n'ont pas pu etre migrees.")

    print(
        f"{len(renames)} adresse(s) corrigee(s). "
        "Les mots de passe, roles et sous-projets sont inchanges."
    )


def reparer_superadmins() -> None:
    """Corrige puis replace uniquement les superadmins sur le code commun."""
    synchroniser_emails_initiaux()
    data = charger()
    targets = [
        user for user in data.get("users", [])
        if isinstance(user, dict)
        and str(user.get("role", "")).strip().casefold() == "superadmin"
        and user.get("active", True) is not False
    ]
    if not targets:
        print("Aucun compte superadmin actif a reparer.")
        return
    try:
        initial_seed = _load_initial_password_seed()
    except RuntimeError as exc:
        print(f"Reparation impossible : {exc}")
        return

    print(
        f"\nCette action reinitialisera uniquement {len(targets)} compte(s) "
        "superadmin vers le code initial commun."
    )
    confirmation = input("Tapez REPARER pour continuer : ").strip()
    if confirmation != "REPARER":
        print("Operation annulee.")
        return

    common_password = shared_initial_password(initial_seed)
    changed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = read_credentials_csv(AUTH.credentials_csv_file)
    rows_by_email = {
        str(row.get("Email", "")).strip().casefold(): dict(row)
        for row in rows
        if str(row.get("Email", "")).strip()
    }
    for user in targets:
        email = str(user.get("email", "")).strip()
        user["password"] = hash_password(common_password)
        user["must_change_password"] = True
        user["password_changed_at"] = changed_at
        user["initial_credentials_generated_at"] = changed_at
        rows_by_email[email.casefold()] = _credential_row(
            user, common_password, "A_TRANSMETTRE", changed_at
        )

    known_emails = {
        str(user.get("email", "")).strip().casefold()
        for user in data.get("users", [])
        if isinstance(user, dict) and str(user.get("email", "")).strip()
    }
    updated_rows = [
        row for email, row in rows_by_email.items() if email in known_emails
    ]
    updated_rows.sort(
        key=lambda item: (
            str(item.get("Role", "")),
            str(item.get("Nom", "")).casefold(),
        )
    )
    export = _sauver_avec_csv(data, updated_rows)
    print(
        "Les comptes superadmin utilisent maintenant le code commun. "
        "Les autres comptes et tous les acces sont inchanges."
    )
    _ouvrir_export(export)


def _portable_archive_path() -> Path:
    configured = os.environ.get("PF_AUTH_PORTABLE_FILE", "").strip()
    if not configured:
        return APP_DIR / PORTABLE_AUTH_ARCHIVE_NAME
    value = Path(os.path.expandvars(configured.strip('"'))).expanduser()
    return value if value.is_absolute() else APP_DIR / value


def _validate_portable_users(data: dict) -> None:
    if not isinstance(data, dict) or not isinstance(data.get("users"), list):
        raise ValueError("Le fichier portable ne contient pas une liste de comptes valide.")
    seen: set[str] = set()
    for entry in data["users"]:
        if not isinstance(entry, dict):
            raise ValueError("Un compte du fichier portable est invalide.")
        email = str(entry.get("email", "")).strip()
        password = str(entry.get("password", "")).strip()
        role = str(entry.get("role", "user")).strip().casefold()
        if not email or "@" not in email or email.casefold() in seen:
            raise ValueError("Une adresse de compte est invalide ou dupliquee.")
        seen.add(email.casefold())
        if role not in KNOWN_ROLES:
            raise ValueError("Un role du fichier portable est invalide.")
        try:
            algorithm, iterations, salt_hex, digest_hex = password.split("$", 3)
            valid_hash = (
                algorithm == "pbkdf2_sha256"
                and 100_000 <= int(iterations) <= 10_000_000
                and len(bytes.fromhex(salt_hex)) >= 16
                and len(bytes.fromhex(digest_hex)) >= 32
            )
        except (TypeError, ValueError, OverflowError):
            valid_hash = False
        if not valid_hash:
            raise ValueError(
                "Le fichier portable contient un mot de passe non hache ou invalide."
            )


def exporter_auth() -> None:
    """Exporte les empreintes et affectations, jamais le CSV en clair."""
    data = charger()
    _validate_portable_users(data)
    users_payload = (
        json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    manifest = {
        "format": PORTABLE_AUTH_FORMAT,
        "version": PORTABLE_AUTH_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "user_count": len(data.get("users", [])),
        "users_sha256": hashlib.sha256(users_payload).hexdigest(),
        "contains_plaintext_passwords": False,
    }
    target = _portable_archive_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp-{os.getpid()}-{time.time_ns()}")
    try:
        with zipfile.ZipFile(
            temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
        ) as archive:
            archive.writestr(PORTABLE_USERS_MEMBER, users_payload)
            archive.writestr(
                PORTABLE_MANIFEST_MEMBER,
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            )
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, target)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
    print(f"\nAcces portables exportes dans : {target.name}")
    print(
        "Cette archive contient uniquement les empreintes PBKDF2 et les affectations, "
        "jamais le CSV ni les mots de passe en clair. Gardez-la confidentielle."
    )


def _next_backup_path(path: Path, stamp: str) -> Path:
    folder = path.parent / "_deleted_backup"
    folder.mkdir(parents=True, exist_ok=True)
    candidate = folder / f"{path.stem}_{stamp}{path.suffix}"
    index = 2
    while candidate.exists():
        candidate = folder / f"{path.stem}_{stamp}_{index}{path.suffix}"
        index += 1
    return candidate


def importer_auth() -> None:
    """Installe sur cet appareil exactement les memes empreintes de connexion."""
    source = _portable_archive_path()
    if not source.exists():
        entered = input(
            f"Chemin de {PORTABLE_AUTH_ARCHIVE_NAME} : "
        ).strip().strip('"')
        if not entered:
            print("Import annule : archive introuvable.")
            return
        source = Path(os.path.expandvars(entered)).expanduser()
    if not source.is_file() or source.stat().st_size > MAX_PORTABLE_ARCHIVE_BYTES:
        print("Archive portable introuvable ou trop volumineuse.")
        return

    try:
        with zipfile.ZipFile(source, "r") as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            expected = {PORTABLE_USERS_MEMBER, PORTABLE_MANIFEST_MEMBER}
            if set(names) != expected or len(names) != len(expected):
                raise ValueError("L'archive contient des fichiers inattendus.")
            if any(info.file_size > MAX_PORTABLE_MEMBER_BYTES for info in infos):
                raise ValueError("Un fichier de l'archive est trop volumineux.")
            users_payload = archive.read(PORTABLE_USERS_MEMBER)
            manifest = json.loads(archive.read(PORTABLE_MANIFEST_MEMBER).decode("utf-8"))
        if (
            not isinstance(manifest, dict)
            or manifest.get("format") != PORTABLE_AUTH_FORMAT
            or manifest.get("version") != PORTABLE_AUTH_VERSION
            or manifest.get("contains_plaintext_passwords") is not False
            or manifest.get("users_sha256") != hashlib.sha256(users_payload).hexdigest()
        ):
            raise ValueError("Le manifeste ou le controle d'integrite est invalide.")
        data = json.loads(users_payload.decode("utf-8"))
        _validate_portable_users(data)
    except (OSError, ValueError, UnicodeError, json.JSONDecodeError, zipfile.BadZipFile) as exc:
        print(f"Import refuse : {exc}")
        return

    confirmation = input(
        "Tapez IMPORTER pour remplacer les comptes de cet appareil : "
    ).strip()
    if confirmation != "IMPORTER":
        print("Import annule.")
        return

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    users_target = USERS_FILE
    users_target.parent.mkdir(parents=True, exist_ok=True)
    if users_target.exists():
        backup = _next_backup_path(users_target, stamp)
        shutil.copy2(users_target, backup)
    write_users_document(users_target, data)

    moved: list[str] = []
    for stale in (AUTH.credentials_csv_file, AUTH.password_reset_requests_file):
        if not stale.exists():
            continue
        try:
            destination = _next_backup_path(stale, stamp)
            shutil.move(str(stale), str(destination))
            moved.append(stale.name)
        except OSError:
            print(f"[!] Fermez {stale.name} puis relancez l'import pour l'archiver.")
    print(
        f"\nImport termine : {len(data.get('users', []))} compte(s) avec les memes "
        "mots de passe que l'appareil source."
    )
    if moved:
        print("Anciennes donnees locales archivees : " + ", ".join(moved))


def _charger_demandes() -> dict:
    path = AUTH.password_reset_requests_file
    if not path.exists():
        return {"requests": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError):
        return {"requests": []}
    return data if isinstance(data, dict) and isinstance(data.get("requests"), list) else {"requests": []}


def demandes_oublis() -> None:
    """Traite une demande et produit un mot de passe temporaire individuel."""
    print("\n=== DEMANDES DE MOT DE PASSE OUBLIE ===")
    print(f"Dossier d'authentification utilise : {AUTH.users_file.parent}")
    print(f"Fichier des demandes : {AUTH.password_reset_requests_file.name}")
    requests_data = _charger_demandes()
    pending = [
        item for item in requests_data.get("requests", [])
        if isinstance(item, dict) and item.get("status") == "pending"
    ]
    if not pending:
        print("\nAucune demande de mot de passe oubliee en attente dans ce dossier.")
        print("\nPour creer une demande :")
        print("  1. Ouvrir 'Mot de passe oublie ?' sur la page de connexion.")
        print("  2. Choisir 'Je ne l'ai plus'.")
        print("  3. Saisir l'email exact puis cliquer sur 'Envoyer la demande'.")
        print("  4. Relancer ensuite le programme 08.")
        print(
            "\nIMPORTANT : le programme 08 doit etre lance sur le meme PC "
            "qui heberge le serveur Path Forward."
        )
        print(
            "Si l'utilisateur a choisi 'J'ai un code temporaire', aucun "
            "ticket administrateur n'est cree : le changement est direct."
        )
        return

    users_data = charger()
    print(f"\n{len(pending)} demande(s) en attente :")
    for index, item in enumerate(pending, 1):
        print(
            f"  {index}. {item.get('email', '?')} - "
            f"{item.get('last_requested_at') or item.get('requested_at', '?')}"
        )
    try:
        selected = int(input("Numero a traiter (0 = annuler) : ").strip() or "0")
    except ValueError:
        print("Numero invalide.")
        return
    if selected == 0:
        print("Operation annulee.")
        return
    if selected < 1 or selected > len(pending):
        print("Numero invalide.")
        return

    request = pending[selected - 1]
    email = str(request.get("email", ""))
    user = trouver(users_data, email)
    if not user or user.get("active", True) is False:
        request["status"] = "rejected"
        request["resolved_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        write_private_json(AUTH.password_reset_requests_file, requests_data)
        print("Compte introuvable ou desactive ; demande classee sans modification.")
        return

    temporary_password = generate_temporary_password(email)
    changed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    user["password"] = hash_password(temporary_password)
    user["must_change_password"] = True
    user["password_changed_at"] = changed_at
    export = _sauver_avec_csv(users_data, _rows_upsert(_credential_row(
        user, temporary_password, "A_TRANSMETTRE", changed_at
    )))

    request["status"] = "resolved"
    request["resolved_at"] = changed_at
    write_private_json(AUTH.password_reset_requests_file, requests_data)
    _ouvrir_export(export)


def ouvrir_liste() -> None:
    path = AUTH.credentials_csv_file
    if not path.exists():
        print("La liste n'existe pas encore. Lancez 07_GENERER_LISTE_IDENTIFIANTS.bat.")
        return
    _ouvrir_export(path)


def acces() -> None:
    data = charger()
    user = demander_compte(data)
    if not user:
        return
    if user.get("role") in {"admin", "superadmin"}:
        print("Ce role a deja acces a tous les projets. Passez-le d'abord en user.")
        return
    user["scopes"] = demander_scopes()
    _sauver_avec_csv(data, _rows_refresh_user(user))


def changer_role() -> None:
    data = charger()
    user = demander_compte(data)
    if not user:
        return
    role = input("Nouveau role [user/admin/superadmin] : ").strip().casefold()
    if role not in KNOWN_ROLES:
        print("Role invalide.")
        return
    user["role"] = role
    if role == "user" and not clean_scopes(user.get("scopes")):
        user["scopes"] = demander_scopes()
    _sauver_avec_csv(data, _rows_refresh_user(user))


def etat(active: bool) -> None:
    data = charger()
    user = demander_compte(data)
    if not user:
        return
    user["active"] = active
    _sauver_avec_csv(data, _rows_refresh_user(user, active=active))


COMMANDS = {
    "lister": lister,
    "verifier": verifier,
    "ajouter": ajouter,
    "motdepasse": motdepasse,
    "liste-initiale": liste_initiale,
    "demandes-oublis": demandes_oublis,
    "ouvrir-liste": ouvrir_liste,
    "email": changer_email,
    "synchroniser-emails": synchroniser_emails_initiaux,
    "reparer-superadmins": reparer_superadmins,
    "exporter-auth": exporter_auth,
    "importer-auth": importer_auth,
    "acces": acces,
    "role": changer_role,
    "activer": lambda: etat(True),
    "desactiver": lambda: etat(False),
}


def main() -> None:
    command = (sys.argv[1] if len(sys.argv) > 1 else "").casefold()
    action = COMMANDS.get(command)
    if not action:
        print(__doc__)
        raise SystemExit(2)
    action()


if __name__ == "__main__":
    main()
