"""Account and credential state in a separate schema of the evidence database."""

import base64
import hashlib
import re
import secrets
import time
from dataclasses import dataclass
from threading import BoundedSemaphore

from pwdlib import PasswordHash

_NAME = re.compile(r"[a-z0-9][a-z0-9_.@-]{0,79}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_DAY = 86400
# A fixed lifetime, not renewed per request: renewal would be a database write
# on every replay and audio request. Sign-out, reset and removal still end a
# session at once.
BROWSER_SESSION_SECONDS = 30 * _DAY


class AccountError(ValueError):
    pass


def account_name(name: str) -> str:
    name = name.strip().lower()
    if not _NAME.fullmatch(name):
        raise AccountError("Enter a valid account name (letters, digits, or . _ @ -).")
    return name


def secret_digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def proof_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


@dataclass(frozen=True)
class Identity:
    name: str
    operator: bool


class SharedAccounts:
    def __init__(self, capture):
        self.capture = capture
        self.hasher = PasswordHash.recommended()
        self.dummy_hash = self.hasher.hash(secrets.token_urlsafe())
        self.password_slots = BoundedSemaphore(2)
        with capture.write():
            capture.db.execute("""
                CREATE SCHEMA IF NOT EXISTS shared;
                CREATE TABLE IF NOT EXISTS shared.accounts (
                    name VARCHAR PRIMARY KEY, password_hash VARCHAR NOT NULL,
                    operator BOOLEAN NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shared.credentials (
                    digest VARCHAR PRIMARY KEY, purpose VARCHAR NOT NULL, owner VARCHAR NOT NULL,
                    expires BIGINT NOT NULL, proof VARCHAR
                );
            """)

    def needs_setup(self) -> bool:
        with self.capture.read() as db:
            return db.execute("SELECT NOT EXISTS (SELECT 1 FROM shared.accounts)").fetchone()[0]

    def _issue(self, purpose: str, owner: str, seconds: int, proof: str | None = None) -> str:
        token = secrets.token_urlsafe(32)
        db = self.capture.db
        now = int(time.time())
        db.execute("DELETE FROM shared.credentials WHERE expires <= ?", [now])
        db.execute("INSERT INTO shared.credentials VALUES (?, ?, ?, ?, ?)",
                   [secret_digest(token), purpose, owner, now + seconds, proof])
        return token

    def setup_code(self) -> str | None:
        with self.capture.write():
            db = self.capture.db
            if db.execute("SELECT 1 FROM shared.accounts LIMIT 1").fetchone():
                return None
            db.execute("DELETE FROM shared.credentials WHERE purpose = 'setup'")
            return self._issue("setup", "", 3600)

    def _new_password(self, password: str) -> str:
        if not 15 <= len(password) <= 128:
            raise AccountError("Use a password of 15 to 128 characters.")
        with self.password_slots:
            return self.hasher.hash(password)

    def _active(self, db, token: str, purpose: str):
        if not _TOKEN.fullmatch(token):
            return None
        return db.execute("""
            SELECT owner, proof FROM shared.credentials WHERE digest = ? AND purpose = ? AND expires > ?
        """, [secret_digest(token), purpose, int(time.time())]).fetchone()

    def redeem(self, purpose: str, token: str, username: str, password: str) -> str:
        """Use a setup, invite or reset code. Returns the account name."""
        username = account_name(username) if purpose == "setup" else ""
        with self.capture.read() as db:
            if self._active(db, token, purpose) is None:
                raise AccountError("This code is invalid or has expired.")
        value = self._new_password(password)
        with self.capture.write():
            db = self.capture.db
            claim = self._active(db, token, purpose)
            if claim is None:
                raise AccountError("This code is invalid or has expired.")
            name = username if purpose == "setup" else claim[0]
            if purpose == "reset":
                db.execute("UPDATE shared.accounts SET password_hash = ? WHERE name = ?", [value, name])
                self._revoke_account(db, name)
            else:
                if purpose == "setup" and db.execute("SELECT 1 FROM shared.accounts LIMIT 1").fetchone():
                    raise AccountError("Setup has already been completed.")
                db.execute("INSERT INTO shared.accounts VALUES (?, ?, ?)", [name, value, purpose == "setup"])
                db.execute("DELETE FROM shared.credentials WHERE digest = ?", [secret_digest(token)])
        return name

    def login(self, name: str, password: str) -> str:
        name = account_name(name)
        if len(password) > 128:
            raise AccountError("Sign-in failed.")
        with self.capture.read() as db:
            row = db.execute("SELECT password_hash FROM shared.accounts WHERE name = ?", [name]).fetchone()
        stored = row[0] if row else ""
        with self.password_slots:
            verified, updated = self.hasher.verify_and_update(password, stored or self.dummy_hash)
        if not stored or not verified:
            raise AccountError("Sign-in failed.")
        with self.capture.write():
            db = self.capture.db
            if not db.execute(
                "SELECT 1 FROM shared.accounts WHERE name = ? AND password_hash = ?", [name, stored],
            ).fetchone():
                raise AccountError("Sign-in failed.")
            if updated:
                db.execute("UPDATE shared.accounts SET password_hash = ? WHERE name = ?", [updated, name])
            return self._issue("browser", name, BROWSER_SESSION_SECONDS)

    def identify(self, token: str, purpose: str) -> Identity | None:
        with self.capture.read() as db:
            grant = self._active(db, token, purpose)
            if grant is None:
                return None
            if purpose == "upload":
                return Identity(grant[0], False)
            account = db.execute("SELECT operator FROM shared.accounts WHERE name = ?", [grant[0]]).fetchone()
            return Identity(grant[0], account[0]) if account else None

    def team(self):
        with self.capture.read() as db:
            return db.execute("""
                SELECT name, CASE WHEN operator THEN 'Operator' ELSE 'Active' END FROM shared.accounts
                UNION ALL SELECT owner, 'Invited' FROM shared.credentials WHERE purpose = 'invite' AND expires > ?
                ORDER BY 1
            """, [int(time.time())]).fetchall()

    def link(self, purpose: str, username: str, *, operator_only: bool = False) -> str:
        name = account_name(username)
        with self.capture.write():
            db = self.capture.db
            row = db.execute("SELECT operator FROM shared.accounts WHERE name = ?", [name]).fetchone()
            if (purpose == "invite" and row) or (purpose == "reset" and (not row or (operator_only and not row[0]))):
                raise AccountError("This action is unavailable for that account.")
            db.execute("DELETE FROM shared.credentials WHERE owner = ? AND purpose = ?", [name, purpose])
            return self._issue(purpose, name, _DAY if purpose == "invite" else 1800)

    @staticmethod
    def _revoke_account(db, name: str) -> None:
        db.execute("DELETE FROM shared.credentials WHERE owner = ? AND purpose <> 'upload'", [name])

    def remove(self, username: str) -> None:
        name = account_name(username)
        with self.capture.write():
            db = self.capture.db
            if db.execute("SELECT 1 FROM shared.accounts WHERE name = ? AND operator", [name]).fetchone():
                raise AccountError("The operator account cannot be removed.")
            db.execute("DELETE FROM shared.accounts WHERE name = ?", [name])
            self._revoke_account(db, name)

    def revoke(self, token: str, purpose: str) -> None:
        with self.capture.write():
            self.capture.db.execute("DELETE FROM shared.credentials WHERE digest = ? AND purpose = ?",
                                    [secret_digest(token), purpose])

    def cli_code(self, browser_token: str, challenge: str) -> str:
        if not _TOKEN.fullmatch(challenge):
            raise AccountError("Invalid CLI challenge.")
        with self.capture.write():
            session = self._active(self.capture.db, browser_token, "browser")
            if session is None:
                raise AccountError("Sign in again.")
            return self._issue("cli-code", session[0], 120, challenge)

    def cli_exchange(self, code: str, verifier: str) -> str:
        if not _TOKEN.fullmatch(verifier):
            raise AccountError("Invalid CLI exchange.")
        challenge = proof_challenge(verifier)
        with self.capture.read() as db:
            claim = self._active(db, code, "cli-code")
            if claim is None or not secrets.compare_digest(challenge, claim[1]):
                raise AccountError("Invalid CLI exchange.")
        with self.capture.write():
            db = self.capture.db
            claim = self._active(db, code, "cli-code")
            if claim is None or not secrets.compare_digest(challenge, claim[1]):
                raise AccountError("Invalid CLI exchange.")
            db.execute("DELETE FROM shared.credentials WHERE digest = ?", [secret_digest(code)])
            return self._issue("timing", claim[0], 30 * _DAY)

    def deployment(self, username: str, *, revoke: bool = False) -> str | None:
        name = account_name(username)
        with self.capture.write():
            self.capture.db.execute("DELETE FROM shared.credentials WHERE purpose = 'upload' AND owner = ?", [name])
            return None if revoke else self._issue("upload", name, 365 * _DAY)

    def deployments(self) -> list[str]:
        with self.capture.read() as db:
            return [row[0] for row in db.execute("""
                SELECT owner FROM shared.credentials WHERE purpose = 'upload' AND expires > ? ORDER BY owner
            """, [int(time.time())]).fetchall()]

    def script_credential(self, name: str, *, revoke: bool, purpose: str = "script") -> str | None:
        """One key per account for scripts: ``script`` reads timings, ``reader``
        also reads call content the way the account's own replay page does."""
        if purpose not in {"script", "reader"}:
            raise AccountError("Unknown key type.")
        with self.capture.write():
            db = self.capture.db
            if not db.execute("SELECT 1 FROM shared.accounts WHERE name = ?", [name]).fetchone():
                raise AccountError("Sign in again.")
            db.execute("DELETE FROM shared.credentials WHERE purpose = ? AND owner = ?", [purpose, name])
            return None if revoke else self._issue(purpose, name, 30 * _DAY)

    def reset_restored_access(self) -> None:
        """An older evidence copy must not reactivate old accounts or grants."""
        with self.capture.write():
            self.capture.db.execute("""
                DELETE FROM shared.credentials;
                DELETE FROM shared.accounts WHERE NOT operator;
                UPDATE shared.accounts SET password_hash = '';
            """)
