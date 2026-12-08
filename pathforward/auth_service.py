from __future__ import annotations

"""Authentification locale portable et autorisation par sous-projet.

Les mots de passe ne sont jamais stockes en clair. Le fichier mutable des
comptes vit dans ``platform_data/auth/users.json`` (ou dans ``PF_USERS``), pas
dans le code source. Les controles d'acces sont effectues par le serveur sur
chaque route : masquer un bouton dans le navigateur n'est jamais considere
comme une autorisation.
"""

import csv
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import SUBSCOPE_PROJECT_OVERRIDE
from .utils import slug


PBKDF2_ALGORITHM = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 600_000
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 128
SESSION_COOKIE = "pf_session"

ROLE_SUPERADMIN = "superadmin"
ROLE_ADMIN = "admin"
ROLE_USER = "user"
KNOWN_ROLES = {ROLE_SUPERADMIN, ROLE_ADMIN, ROLE_USER}

ALL_PROJECT_SLUGS = {
    "all", "tout", "tous", "consolidation", "consolidated", "global", "overview"
}

MAX_FAILED_ATTEMPTS = 5
MAX_CLIENT_FAILED_ATTEMPTS = 20
LOCKOUT_SECONDS = 300.0
MAX_SESSIONS_PER_USER = 5
PASSWORD_RESET_WINDOW_SECONDS = 900.0
MAX_PASSWORD_RESET_REQUESTS_PER_LOGIN = 3
MAX_PASSWORD_RESET_REQUESTS_PER_CLIENT = 10

CREDENTIALS_CSV_FIELDS = [
    "Nom",
    "Email",
    "Role",
    "Sous-projets",
    "Mot de passe temporaire",
    "Statut",
    "Date generation",
    "Date utilisation",
    "Instruction",
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    """Retourne une empreinte PBKDF2-HMAC-SHA256 salee et non reversible."""
    if not password:
        raise ValueError("Le mot de passe ne peut pas etre vide.")
    salt = secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, int(iterations)
    )
    return f"{PBKDF2_ALGORITHM}${int(iterations)}${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations, salt_hex, expected = str(stored).split("$", 3)
        if algorithm != PBKDF2_ALGORITHM:
            return False
        salt = bytes.fromhex(salt_hex)
        rounds = int(iterations)
        if rounds < 100_000 or rounds > 10_000_000:
            return False
        derived = hashlib.pbkdf2_hmac(
            "sha256", str(password).encode("utf-8"), salt, rounds
        )
    except (TypeError, ValueError, OverflowError):
        return False
    return hmac.compare_digest(derived.hex(), expected)


def password_hash_needs_upgrade(stored: str) -> bool:
    try:
        algorithm, iterations, _salt, _hash = str(stored).split("$", 3)
        return algorithm != PBKDF2_ALGORITHM or int(iterations) < PBKDF2_ITERATIONS
    except (TypeError, ValueError):
        return True


def _password_hash_iterations(stored: str) -> int:
    try:
        algorithm, iterations, _salt, _hash = str(stored).split("$", 3)
        return int(iterations) if algorithm == PBKDF2_ALGORITHM else 0
    except (TypeError, ValueError):
        return 0


def _timing_padding(stored: str) -> None:
    """Uniformise le coût des anciennes empreintes pour limiter l'énumération."""
    remaining = PBKDF2_ITERATIONS - _password_hash_iterations(stored)
    if remaining > 0:
        hashlib.pbkdf2_hmac("sha256", b"path-forward-padding", b"fixed-padding", remaining)


def validate_new_password(password: str, identity: str = "") -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Le nouveau mot de passe doit contenir au moins {MIN_PASSWORD_LENGTH} caracteres.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError(f"Le nouveau mot de passe ne peut pas depasser {MAX_PASSWORD_LENGTH} caracteres.")
    compact_password = slug(password).replace("_", "")
    compact_identity = slug(str(identity).split("@", 1)[0]).replace("_", "")
    if compact_identity and len(compact_identity) >= 4 and compact_identity in compact_password:
        raise ValueError("Le mot de passe ne doit pas contenir votre identifiant.")


def generate_temporary_password(identity: str = "", length: int = 18) -> str:
    """Genere un mot de passe temporaire lisible, aleatoire et conforme."""
    lower = "abcdefghjkmnpqrstuvwxyz"
    upper = "ABCDEFGHJKMNPQRSTUVWXYZ"
    digits = "23456789"
    symbols = "!#%+-_"
    alphabet = lower + upper + digits + symbols
    size = max(16, int(length))
    for _attempt in range(100):
        chars = [
            secrets.choice(lower),
            secrets.choice(upper),
            secrets.choice(digits),
            secrets.choice(symbols),
        ]
        chars.extend(secrets.choice(alphabet) for _ in range(size - len(chars)))
        secrets.SystemRandom().shuffle(chars)
        password = "".join(chars)
        try:
            validate_new_password(password, identity)
            return password
        except ValueError:
            continue
    raise RuntimeError("Generation du mot de passe temporaire impossible.")


def clean_scopes(raw: Any) -> list[dict[str, str]]:
    """Normalise une liste de perimetres sans autoriser un joker global cache."""
    result: list[dict[str, str]] = []
    if raw in ("*", None):
        return result
    items = raw if isinstance(raw, list) else [raw]
    seen: set[tuple[str, str]] = set()
    for item in items:
        if isinstance(item, str):
            project, sub = "", item.strip()
        elif isinstance(item, dict):
            project = str(item.get("project", "")).strip()
            sub = str(item.get("sub", "*")).strip() or "*"
        else:
            continue
        if not sub or (sub == "*" and not project):
            continue
        key = (slug(project), slug(sub))
        if key in seen:
            continue
        seen.add(key)
        result.append({"project": project, "sub": sub})
    return result


def read_users_document(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(value, list):
        return {"users": value}
    if not isinstance(value, dict):
        raise ValueError("Le fichier des comptes doit contenir un objet JSON.")
    value.setdefault("users", [])
    if not isinstance(value["users"], list):
        raise ValueError("La cle users doit contenir une liste.")
    return value


def write_private_json(path: Path, data: dict[str, Any]) -> None:
    """Ecriture JSON atomique avec permissions privees quand disponibles."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    try:
        temporary.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def write_users_document(path: Path, data: dict[str, Any]) -> None:
    """Ecriture atomique : un arret ne peut pas laisser un JSON a moitie ecrit."""
    write_private_json(path, data)


def read_credentials_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter=";")
        return [
            {field: str(row.get(field, "") or "") for field in CREDENTIALS_CSV_FIELDS}
            for row in reader
            if str(row.get("Email", "") or "").strip()
        ]


def write_credentials_csv(path: Path, rows: list[dict[str, str]]) -> None:
    """Met a jour atomiquement le CSV confidentiel unique."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    try:
        with temporary.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(
                stream, fieldnames=CREDENTIALS_CSV_FIELDS, delimiter=";", extrasaction="ignore"
            )
            writer.writeheader()
            for row in rows:
                writer.writerow({field: str(row.get(field, "") or "") for field in CREDENTIALS_CSV_FIELDS})
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def upsert_credentials_row(path: Path, row: dict[str, str]) -> None:
    rows = read_credentials_csv(path)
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
    write_credentials_csv(path, rows)


def mark_temporary_credential_used(path: Path, email: str, used_at: str) -> None:
    if not path.exists():
        return
    rows = read_credentials_csv(path)
    found = False
    for row in rows:
        if str(row.get("Email", "")).strip().casefold() == str(email).strip().casefold():
            row["Mot de passe temporaire"] = ""
            row["Statut"] = "UTILISE"
            row["Date utilisation"] = used_at
            row["Instruction"] = "Mot de passe temporaire utilise et invalide"
            found = True
            break
    if found:
        write_credentials_csv(path, rows)


class AuthService:
    def __init__(self, settings):
        self.settings = settings
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._users: list[dict[str, Any]] = []
        self._users_signature: tuple[int, int] | None = None
        self._failures: dict[str, tuple[int, float]] = {}
        self._password_reset_attempts: dict[str, list[float]] = {}
        self._load_error = ""
        self.absolute_seconds = max(
            900.0, float(os.environ.get("PF_SESSION_HOURS", "8")) * 3600.0
        )
        self.idle_seconds = max(
            300.0, float(os.environ.get("PF_SESSION_IDLE_MINUTES", "30")) * 60.0
        )
        self._dummy_hash = hash_password(secrets.token_urlsafe(24))
        self._bootstrap_users_file()
        self.reload_users(force=True)

    # ---------- Fichier portable des comptes ----------
    @property
    def users_file(self) -> Path:
        configured = os.environ.get("PF_USERS") or self.settings.raw.get("users_file")
        if configured:
            path = Path(os.path.expandvars(str(configured))).expanduser()
            return path if path.is_absolute() else Path(self.settings.base_dir) / path
        return Path(self.settings.platform_dir) / "auth" / "users.json"

    @property
    def audit_file(self) -> Path:
        return self.users_file.parent / "audit.log"

    @property
    def password_reset_requests_file(self) -> Path:
        return self.users_file.parent / "password_reset_requests.json"

    @property
    def credentials_csv_file(self) -> Path:
        return self.users_file.parent / "identifiants_utilisateurs.csv"

    def _bootstrap_users_file(self) -> None:
        target = self.users_file
        if target.exists():
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
            return

        base = Path(self.settings.base_dir)
        candidates = [
            base / "users.json",
            base / "user.json",  # nom utilise par l'ancienne tentative
            base / "bundled_assets" / "auth" / "users.initial.json",
        ]
        source = next((path for path in candidates if path.exists() and path.is_file()), None)
        if source:
            try:
                data = read_users_document(source)
                # Les mots de passe livres sont temporaires : chaque personne
                # doit en choisir un nouveau lors de sa premiere connexion.
                for entry in data.get("users", []):
                    if isinstance(entry, dict):
                        entry["must_change_password"] = True
                write_users_document(target, data)
                print(f"[AUTH] Comptes initiaux copies dans {target.parent.name}/{target.name}")
                return
            except Exception as exc:
                print(f"[AUTH] Import des comptes initiaux impossible : {exc}")

        write_users_document(target, {
            "_aide": "Utiliser python gerer_comptes.py ajouter pour creer le premier compte.",
            "users": [],
        })
        print("[AUTH] Aucun compte initial : fichier vide cree. Utilisez gerer_comptes.py.")

    def _signature(self) -> tuple[int, int] | None:
        try:
            stat = self.users_file.stat()
            return stat.st_mtime_ns, stat.st_size
        except OSError:
            return None

    def reload_users(self, force: bool = False) -> None:
        signature = self._signature()
        with self._lock:
            if not force and signature == self._users_signature:
                return
            self._users_signature = signature
            self._load_error = ""
            if signature is None:
                self._users = []
                self._load_error = "Fichier des comptes introuvable."
                return
            try:
                raw = read_users_document(self.users_file)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                self._users = []
                self._load_error = f"Fichier des comptes illisible : {exc}"
                return

            users: list[dict[str, Any]] = []
            emails: set[str] = set()
            for entry in raw.get("users", []):
                if not isinstance(entry, dict):
                    continue
                email = str(entry.get("email", "")).strip()
                password = str(entry.get("password", ""))
                email_key = email.casefold()
                if not email or not password or email_key in emails:
                    continue
                emails.add(email_key)
                role = str(entry.get("role", ROLE_USER)).casefold().strip()
                if role not in KNOWN_ROLES:
                    role = ROLE_USER
                users.append({
                    "email": email,
                    "name": str(entry.get("name", "") or email.split("@", 1)[0]),
                    "role": role,
                    "password": password,
                    "scopes": clean_scopes(entry.get("scopes")),
                    "active": entry.get("active", True) is not False,
                    "must_change_password": bool(entry.get("must_change_password", False)),
                })
            self._users = users
            if not users:
                self._load_error = "Aucun compte valide. Lancez gerer_comptes.py ajouter."

    @property
    def load_error(self) -> str:
        return self._load_error

    def all_users(self) -> list[dict[str, Any]]:
        self.reload_users()
        with self._lock:
            return [
                {key: value for key, value in user.items() if key != "password"}
                for user in self._users
            ]

    def _find_user(self, login: str) -> dict[str, Any] | None:
        wanted = str(login or "").strip().casefold()
        if not wanted:
            return None
        exact = next((u for u in self._users if u["email"].casefold() == wanted), None)
        if exact:
            return exact
        # L'identifiant court reste accepte uniquement s'il est unique.
        local = slug(wanted)
        matches = [u for u in self._users if slug(u["email"].split("@", 1)[0]) == local]
        return matches[0] if len(matches) == 1 else None

    def _update_account(self, email: str, updates: dict[str, Any]) -> None:
        data = read_users_document(self.users_file)
        found = False
        for entry in data.get("users", []):
            if isinstance(entry, dict) and str(entry.get("email", "")).casefold() == email.casefold():
                entry.update(updates)
                found = True
                break
        if not found:
            raise KeyError("Compte introuvable.")
        write_users_document(self.users_file, data)
        self._users_signature = None
        self.reload_users(force=True)

    # ---------- Sessions ----------
    @staticmethod
    def _session_key(token: str) -> str:
        return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()

    @staticmethod
    def _ua_key(user_agent: str) -> str:
        return hashlib.sha256(str(user_agent or "").encode("utf-8")).hexdigest()

    @staticmethod
    def _password_key(password_hash: str) -> str:
        return hashlib.sha256(str(password_hash or "").encode("utf-8")).hexdigest()

    @staticmethod
    def _failure_key(login: str, client_key: str) -> str:
        value = f"{str(login).strip().casefold()}|{client_key}"
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _client_failure_key(client_key: str) -> str:
        return "client:" + hashlib.sha256(str(client_key).encode("utf-8")).hexdigest()

    @staticmethod
    def _sub_key(value: str) -> str:
        """Regroupe uniquement les variantes certaines d'un même sous-projet."""
        key = slug(value)
        aliases = {
            "france_jd": "france_jacob_delafon",
            "france_jacob_delafon": "france_jacob_delafon",
            "tanger": "tangier",
            "tangier": "tangier",
            "pricing": "pricing_optimization",
            "supply_chain": "supply_chain_cost_to_serve",
            "supply_chain_and_cost_to_serve": "supply_chain_cost_to_serve",
            "supply_chain_cost_to_serve": "supply_chain_cost_to_serve",
        }
        return aliases.get(key, key)

    def _purge(self) -> None:
        now = time.time()
        for key in [
            key for key, session in self._sessions.items()
            if session["absolute_expires"] <= now or session["idle_expires"] <= now
        ]:
            self._sessions.pop(key, None)
        mono = time.monotonic()
        for key in [key for key, (_count, until) in self._failures.items() if until and until <= mono]:
            self._failures.pop(key, None)

    def login(
        self, login: str, password: str, client_key: str = "", user_agent: str = ""
    ) -> tuple[str, dict[str, Any] | None, str]:
        if len(str(login or "")) > 320 or len(str(password or "")) > MAX_PASSWORD_LENGTH:
            return "", None, "Identifiant ou mot de passe incorrect."
        self.reload_users()
        with self._lock:
            if self._load_error:
                self._audit("login_config_error", client=client_key)
                return "", None, "Configuration des comptes indisponible. Contactez un administrateur."

            self._purge()
            failure_key = self._failure_key(login, client_key)
            client_failure_key = self._client_failure_key(client_key)
            attempts, blocked_until = self._failures.get(failure_key, (0, 0.0))
            client_attempts, client_blocked_until = self._failures.get(
                client_failure_key, (0, 0.0)
            )
            blocked_until = max(blocked_until, client_blocked_until)
            if blocked_until > time.monotonic():
                wait = int(blocked_until - time.monotonic()) + 1
                return "", None, f"Trop de tentatives. Reessayez dans {wait} secondes."

            user = self._find_user(login)
            stored = user["password"] if user else self._dummy_hash
            valid = verify_password(password, stored)
            _timing_padding(stored)
            if not user or not user.get("active") or not valid:
                attempts += 1
                until = time.monotonic() + LOCKOUT_SECONDS if attempts >= MAX_FAILED_ATTEMPTS else 0.0
                self._failures[failure_key] = (0 if until else attempts, until)
                client_attempts += 1
                client_until = (
                    time.monotonic() + LOCKOUT_SECONDS
                    if client_attempts >= MAX_CLIENT_FAILED_ATTEMPTS else 0.0
                )
                self._failures[client_failure_key] = (
                    0 if client_until else client_attempts, client_until
                )
                self._audit("login_failed", subject=slug(login), client=client_key)
                return "", None, "Identifiant ou mot de passe incorrect."

            self._failures.pop(failure_key, None)
            self._failures.pop(client_failure_key, None)
            if password_hash_needs_upgrade(user["password"]):
                self._update_account(user["email"], {
                    "password": hash_password(password),
                    "password_rehashed_at": _utc_now(),
                })
                user = self._find_user(user["email"]) or user

            now = time.time()
            token = secrets.token_urlsafe(32)
            session_key = self._session_key(token)
            self._sessions[session_key] = {
                "email": user["email"],
                "created": now,
                "last_seen": now,
                "idle_expires": now + self.idle_seconds,
                "absolute_expires": now + self.absolute_seconds,
                "csrf": secrets.token_urlsafe(32),
                "ua": self._ua_key(user_agent),
                "password_key": self._password_key(user["password"]),
            }
            user_sessions = sorted(
                (
                    (key, session) for key, session in self._sessions.items()
                    if session["email"].casefold() == user["email"].casefold()
                ),
                key=lambda item: item[1]["created"],
            )
            for old_key, _old in user_sessions[:-MAX_SESSIONS_PER_USER]:
                self._sessions.pop(old_key, None)
            self._audit("login_success", subject=user["email"], client=client_key)
            return token, user, ""

    def session_user(self, token: str, user_agent: str = "") -> dict[str, Any] | None:
        if not token:
            return None
        self.reload_users()
        with self._lock:
            self._purge()
            key = self._session_key(token)
            session = self._sessions.get(key)
            if not session:
                return None
            if session.get("ua") and not hmac.compare_digest(session["ua"], self._ua_key(user_agent)):
                self._sessions.pop(key, None)
                return None
            user = next(
                (u for u in self._users if u["email"].casefold() == session["email"].casefold()),
                None,
            )
            if not user or not user.get("active"):
                self._sessions.pop(key, None)
                return None
            if not hmac.compare_digest(
                str(session.get("password_key", "")), self._password_key(user["password"])
            ):
                # Un reset via gerer_comptes.py révoque immédiatement toutes
                # les sessions créées avec l'ancien mot de passe.
                self._sessions.pop(key, None)
                return None
            now = time.time()
            session["last_seen"] = now
            session["idle_expires"] = min(now + self.idle_seconds, session["absolute_expires"])
            return user

    def csrf_token(self, token: str) -> str:
        with self._lock:
            session = self._sessions.get(self._session_key(token))
            return str(session.get("csrf", "")) if session else ""

    def validate_csrf(self, token: str, provided: str) -> bool:
        expected = self.csrf_token(token)
        return bool(expected and provided and hmac.compare_digest(expected, str(provided)))

    def logout(self, token: str, client_key: str = "") -> None:
        with self._lock:
            session = self._sessions.pop(self._session_key(token), None)
            self._audit(
                "logout",
                subject=str(session.get("email", "")) if session else "",
                client=client_key,
            )

    def change_password(
        self,
        token: str,
        current_password: str,
        new_password: str,
        user_agent: str = "",
        client_key: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            user = self.session_user(token, user_agent=user_agent)
            if not user:
                raise PermissionError("Session expiree. Reconnectez-vous.")
            was_temporary = bool(user.get("must_change_password"))
            if not verify_password(current_password, user["password"]):
                self._audit("password_change_failed", subject=user["email"], client=client_key)
                raise ValueError("Le mot de passe actuel est incorrect.")
            validate_new_password(new_password, user["email"])
            if verify_password(new_password, user["password"]):
                raise ValueError("Le nouveau mot de passe doit etre different de l'ancien.")
            changed_at = _utc_now()
            self._update_account(user["email"], {
                "password": hash_password(new_password),
                "must_change_password": False,
                "password_changed_at": changed_at,
            })
            if was_temporary:
                try:
                    mark_temporary_credential_used(
                        self.credentials_csv_file, user["email"], changed_at
                    )
                except (OSError, ValueError, csv.Error):
                    # Le mot de passe est deja invalide dans users.json. Une
                    # feuille CSV ouverte dans Excel ne doit pas bloquer le compte.
                    self._audit("credentials_csv_update_failed", subject=user["email"])

            current_key = self._session_key(token)
            for key in [
                key for key, session in self._sessions.items()
                if key != current_key and session["email"].casefold() == user["email"].casefold()
            ]:
                self._sessions.pop(key, None)
            session = self._sessions.get(current_key)
            if session:
                session["csrf"] = secrets.token_urlsafe(32)
                session["last_seen"] = time.time()
            refreshed = self._find_user(user["email"])
            if session and refreshed:
                session["password_key"] = self._password_key(refreshed["password"])
            self._audit("password_changed", subject=user["email"], client=client_key)
            return refreshed or user

    def reset_with_temporary_password(
        self,
        login: str,
        temporary_password: str,
        new_password: str,
        client_key: str = "",
    ) -> dict[str, Any]:
        """Consomme le mot de passe temporaire courant, une seule fois."""
        generic_error = "Email ou mot de passe temporaire incorrect, expire ou deja utilise."
        if (
            not str(login or "").strip()
            or len(str(login)) > 320
            or len(str(temporary_password or "")) > MAX_PASSWORD_LENGTH
        ):
            raise ValueError(generic_error)
        validate_new_password(str(new_password or ""), str(login or ""))
        self.reload_users()
        with self._lock:
            if self._load_error:
                raise ValueError("Configuration des comptes indisponible. Contactez un administrateur.")
            self._purge()
            rate_login = "temporary-reset:" + str(login)
            rate_client = "temporary-reset:" + str(client_key)
            failure_key = self._failure_key(rate_login, client_key)
            client_failure_key = self._client_failure_key(rate_client)
            attempts, blocked_until = self._failures.get(failure_key, (0, 0.0))
            client_attempts, client_blocked_until = self._failures.get(
                client_failure_key, (0, 0.0)
            )
            blocked_until = max(blocked_until, client_blocked_until)
            if blocked_until > time.monotonic():
                wait = int(blocked_until - time.monotonic()) + 1
                raise ValueError(f"Trop de tentatives. Reessayez dans {wait} secondes.")

            user = self._find_user(login)
            stored = user["password"] if user else self._dummy_hash
            valid = verify_password(temporary_password, stored)
            _timing_padding(stored)
            if not user or not user.get("active") or not user.get("must_change_password") or not valid:
                attempts += 1
                until = time.monotonic() + LOCKOUT_SECONDS if attempts >= MAX_FAILED_ATTEMPTS else 0.0
                self._failures[failure_key] = (0 if until else attempts, until)
                client_attempts += 1
                client_until = (
                    time.monotonic() + LOCKOUT_SECONDS
                    if client_attempts >= MAX_CLIENT_FAILED_ATTEMPTS else 0.0
                )
                self._failures[client_failure_key] = (
                    0 if client_until else client_attempts, client_until
                )
                self._audit("temporary_password_reset_failed", client=client_key)
                raise ValueError(generic_error)

            validate_new_password(new_password, user["email"])
            if verify_password(new_password, stored):
                raise ValueError("Le nouveau mot de passe doit etre different du mot de passe temporaire.")
            self._failures.pop(failure_key, None)
            self._failures.pop(client_failure_key, None)
            changed_at = _utc_now()
            self._update_account(user["email"], {
                "password": hash_password(new_password),
                "must_change_password": False,
                "password_changed_at": changed_at,
                "temporary_password_consumed_at": changed_at,
            })
            for key in [
                key for key, session in self._sessions.items()
                if session["email"].casefold() == user["email"].casefold()
            ]:
                self._sessions.pop(key, None)
            try:
                mark_temporary_credential_used(
                    self.credentials_csv_file, user["email"], changed_at
                )
            except (OSError, ValueError, csv.Error):
                self._audit("credentials_csv_update_failed", subject=user["email"])
            refreshed = self._find_user(user["email"])
            self._audit("temporary_password_consumed", subject=user["email"], client=client_key)
            return refreshed or user

    # ---------- Mot de passe oublie ----------
    @staticmethod
    def _reset_rate_key(prefix: str, value: str) -> str:
        digest = hashlib.sha256(str(value or "").strip().casefold().encode("utf-8")).hexdigest()
        return f"{prefix}:{digest}"

    def _allow_password_reset_request(self, login: str, client_key: str) -> bool:
        now = time.monotonic()
        limits = (
            (self._reset_rate_key("login", login), MAX_PASSWORD_RESET_REQUESTS_PER_LOGIN),
            (self._reset_rate_key("client", client_key), MAX_PASSWORD_RESET_REQUESTS_PER_CLIENT),
        )
        allowed = True
        for key, maximum in limits:
            recent = [
                stamp for stamp in self._password_reset_attempts.get(key, [])
                if now - stamp < PASSWORD_RESET_WINDOW_SECONDS
            ]
            if len(recent) >= maximum:
                allowed = False
            recent.append(now)
            self._password_reset_attempts[key] = recent[-maximum:]
        return allowed

    def request_password_reset(self, login: str, client_key: str = "") -> None:
        """Enregistre une demande sans jamais reveler si le compte existe."""
        normalized = str(login or "").strip()
        if not normalized or len(normalized) > 320:
            self._audit("password_reset_request_ignored", client=client_key)
            return
        self.reload_users()
        with self._lock:
            if not self._allow_password_reset_request(normalized, client_key):
                self._audit("password_reset_request_limited", client=client_key)
                return
            user = self._find_user(normalized)
            if not user or not user.get("active"):
                self._audit("password_reset_request_unknown", client=client_key)
                return

            path = self.password_reset_requests_file
            data: dict[str, Any] = {"requests": []}
            try:
                loaded = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else data
                if isinstance(loaded, dict) and isinstance(loaded.get("requests"), list):
                    data = loaded
            except (OSError, ValueError, json.JSONDecodeError):
                data = {"requests": []}

            now = _utc_now()
            pending = next((
                item for item in data["requests"]
                if isinstance(item, dict)
                and str(item.get("email", "")).casefold() == user["email"].casefold()
                and item.get("status") == "pending"
            ), None)
            if pending:
                pending["last_requested_at"] = now
                pending["request_count"] = min(99, int(pending.get("request_count", 1)) + 1)
            else:
                data["requests"].append({
                    "id": secrets.token_urlsafe(12),
                    "email": user["email"],
                    "requested_at": now,
                    "last_requested_at": now,
                    "request_count": 1,
                    "status": "pending",
                })
            # Conserver un historique raisonnable sans laisser grossir le fichier.
            data["requests"] = data["requests"][-500:]
            write_private_json(path, data)
            self._audit("password_reset_requested", subject=user["email"], client=client_key)

    def pending_password_reset_count(self) -> int:
        try:
            data = json.loads(self.password_reset_requests_file.read_text(encoding="utf-8-sig"))
            requests = data.get("requests", []) if isinstance(data, dict) else []
            return sum(
                1 for item in requests
                if isinstance(item, dict) and item.get("status") == "pending"
            )
        except (OSError, ValueError, json.JSONDecodeError):
            return 0

    def public_user(self, user: dict[str, Any], csrf_token: str = "") -> dict[str, Any]:
        role = user.get("role", ROLE_USER)
        result = {
            "email": user.get("email", ""),
            "name": user.get("name", ""),
            "role": role,
            "isAdmin": role in {ROLE_ADMIN, ROLE_SUPERADMIN},
            "isSuperAdmin": role == ROLE_SUPERADMIN,
            "mustChangePassword": bool(user.get("must_change_password")),
            "scopes": user.get("scopes", []),
        }
        if csrf_token:
            result["csrfToken"] = csrf_token
        return result

    # ---------- Autorisation ----------
    @staticmethod
    def is_superadmin(user: dict[str, Any] | None) -> bool:
        return bool(user and user.get("role") == ROLE_SUPERADMIN)

    @staticmethod
    def is_admin(user: dict[str, Any] | None) -> bool:
        return bool(user and user.get("role") in {ROLE_ADMIN, ROLE_SUPERADMIN})

    @staticmethod
    def _inferred_project(sub: str) -> str:
        return str(SUBSCOPE_PROJECT_OVERRIDE.get(slug(sub), ""))

    def can_access(self, user: dict[str, Any] | None, project: str, sub: str | None = None) -> bool:
        if not user:
            return False
        if self.is_admin(user):
            return True
        project_slug = slug(project)
        if not project_slug or project_slug in ALL_PROJECT_SLUGS:
            return False
        sub_slug = self._sub_key(sub) if sub else ""
        if sub_slug in ALL_PROJECT_SLUGS:
            return False

        for scope in user.get("scopes", []):
            scope_sub = str(scope.get("sub", ""))
            scope_project = str(scope.get("project", "")) or self._inferred_project(scope_sub)
            scope_project_slug = slug(scope_project)
            if not scope_project_slug:
                # Une portée sans projet explicite et sans règle connue reste
                # fermée. Cela évite qu'un nom de feuille identique ouvre un
                # autre projet par accident.
                continue
            if scope_project_slug and scope_project_slug != project_slug:
                continue
            if not sub_slug:
                if scope_project_slug == project_slug:
                    return True
                continue
            if scope_sub == "*" and scope_project_slug == project_slug:
                return True
            if self._sub_key(scope_sub) == sub_slug:
                return True
        return False

    def visible_subs(
        self, user: dict[str, Any], project: str, subs: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if self.is_admin(user):
            return list(subs)
        return [sub for sub in subs if self.can_access(user, project, str(sub.get("name", "")))]

    def filter_data(self, user: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        result = dict(data)
        result["user"] = self.public_user(user)
        if not data.get("ok") or self.is_admin(user):
            return result
        projects: list[dict[str, Any]] = []
        for project in data.get("projects", []):
            label = str(project.get("label", ""))
            if slug(label) in ALL_PROJECT_SLUGS:
                continue
            subs = self.visible_subs(user, label, project.get("subs", []))
            if subs:
                projects.append({**project, "subs": subs})
        result["projects"] = projects
        try:
            from .excel_service import projects_revision
            result["contentRevision"] = projects_revision(projects)
        except Exception:
            result.pop("contentRevision", None)
        return result

    def filter_project_items(
        self, user: dict[str, Any], project: str, items: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if self.is_admin(user):
            return items
        return [
            item for item in items
            if self.can_access(user, project, str(item.get("sub", "")))
        ]

    # ---------- Journal sans secret ----------
    def _audit(self, event: str, subject: str = "", client: str = "") -> None:
        try:
            path = self.audit_file
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > 5_000_000:
                previous = path.with_suffix(".log.1")
                try:
                    os.replace(path, previous)
                except OSError:
                    pass
            record = {
                "time": _utc_now(),
                "event": str(event),
                "subject": str(subject)[:160],
                "client": hashlib.sha256(str(client).encode("utf-8")).hexdigest()[:16] if client else "",
            }
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except OSError:
            pass
