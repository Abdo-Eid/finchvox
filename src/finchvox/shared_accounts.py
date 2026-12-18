"""Account and credential state in a separate schema of the evidence database."""

import base64
import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass
from threading import BoundedSemaphore, Lock
from uuid import uuid4

import duckdb
from loguru import logger
from pwdlib import PasswordHash

from finchvox.recording_store import RecordingStoreMismatch

# The accounts schema holds password hashes and digests of keys that can never be
# issued again, so it is migrated in place: never rebuilt, dropped or exported.
ACCOUNTS_VERSION = 2
# The stored purpose of each reading credential. A timing key ("Numbers only")
# reads timings, counts and names; a content key ("Everything") also reads what
# was said. A CLI token comes from `finchvox login` and reads like a timing key.
TIMING_KEY = "timing_key"
CONTENT_KEY = "content_key"
CLI_TOKEN = "cli"
ASSISTANT_KEYS = (TIMING_KEY, CONTENT_KEY)
# An upload key lives until it is replaced or revoked: it sits inside every
# deployed agent's settings, so an expiry would stop all uploads at once.
NO_EXPIRY = 2**62
_TABLES = """
    CREATE TABLE IF NOT EXISTS shared.accounts (
        name VARCHAR PRIMARY KEY, password_hash VARCHAR NOT NULL,
        operator BOOLEAN NOT NULL
    );
    CREATE TABLE IF NOT EXISTS shared.credentials (
        digest VARCHAR PRIMARY KEY, purpose VARCHAR NOT NULL, owner VARCHAR NOT NULL,
        expires BIGINT NOT NULL, proof VARCHAR,
        id VARCHAR, name VARCHAR, last_used BIGINT
    );
"""
# The statements that move the schema from each version to the next, applied in
# order inside the startup transaction. Add one entry whenever _TABLES changes.
_MIGRATIONS = {
    1: (
        "ALTER TABLE shared.credentials ADD COLUMN id VARCHAR",
        "ALTER TABLE shared.credentials ADD COLUMN name VARCHAR",
        "ALTER TABLE shared.credentials ADD COLUMN last_used BIGINT",
        "UPDATE shared.credentials SET id = replace(uuid()::VARCHAR, '-', '') WHERE purpose IN ('script', 'reader')",
        "UPDATE shared.credentials SET purpose = 'timing_key' WHERE purpose = 'script'",
        "UPDATE shared.credentials SET purpose = 'content_key' WHERE purpose = 'reader'",
        "UPDATE shared.credentials SET purpose = 'cli' WHERE purpose = 'timing'",
        f"UPDATE shared.credentials SET expires = {NO_EXPIRY} WHERE purpose = 'upload'",
    ),
}
_NAME = re.compile(r"[a-z0-9][a-z0-9_.@-]{0,79}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_DAY = 86400
# A fixed lifetime, not renewed per request: renewal would be a database write
# on every replay and audio request. Sign-out, reset and removal still end a
# session at once.
BROWSER_SESSION_SECONDS = 30 * _DAY
MAX_ASSISTANT_KEYS = 10
_KEY_USE_INTERVAL = 60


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
    credential_id: str | None = None
    credential_name: str | None = None
    last_used: int | None = None


@dataclass(frozen=True)
class AssistantKey:
    id: str
    name: str
    purpose: str
    expires: int
    last_used: int | None


def _layout(db) -> str:
    rows = db.execute("""
        SELECT table_name, column_name, ordinal_position, data_type, is_nullable
        FROM information_schema.columns
        WHERE table_catalog = current_database() AND table_schema = 'shared' AND table_name <> 'schema_version'
        ORDER BY table_name, ordinal_position
    """).fetchall()
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def _expected_layout() -> str:
    with duckdb.connect() as scratch:
        scratch.execute("CREATE SCHEMA shared")
        scratch.execute(_TABLES)
        return _layout(scratch)


def _refuse(reason: str):
    raise RecordingStoreMismatch(
        f"The accounts tables in this database {reason}. Nothing was changed. "
        "Start it with the Finchvox version that last opened it."
    )


def _open_schema(db) -> None:
    """Create, stamp or migrate the accounts schema. Runs inside the caller's write transaction."""
    db.execute("CREATE SCHEMA IF NOT EXISTS shared")
    tables = {name for (name,) in db.execute("""
        SELECT table_name FROM information_schema.tables
        WHERE table_catalog = current_database() AND table_schema = 'shared'
    """).fetchall()}
    if "schema_version" in tables:
        stamps = db.execute("SELECT version FROM shared.schema_version").fetchall()
        if len(stamps) != 1 or not isinstance(stamps[0][0], int):
            _refuse(f"have {len(stamps)} version stamps instead of one")
        [(version,)] = stamps
    elif tables:
        _refuse("have no version stamp")
    else:
        db.execute(_TABLES)
        version = ACCOUNTS_VERSION
    if version > ACCOUNTS_VERSION:
        _refuse(f"were written by a newer Finchvox (accounts version {version}; this one reads {ACCOUNTS_VERSION})")
    while version < ACCOUNTS_VERSION:
        if version not in _MIGRATIONS:
            _refuse(f"use accounts version {version}, which this Finchvox cannot migrate")
        for statement in _MIGRATIONS[version]:
            db.execute(statement)
        version += 1
    if _layout(db) != _expected_layout():
        _refuse(f"don't match accounts version {ACCOUNTS_VERSION}")
    db.execute("CREATE TABLE IF NOT EXISTS shared.schema_version (version INTEGER NOT NULL)")
    db.execute("DELETE FROM shared.schema_version")
    db.execute("INSERT INTO shared.schema_version VALUES (?)", [version])


class SharedAccounts:
    def __init__(self, capture):
        self.capture = capture
        self.hasher = PasswordHash.recommended()
        self.dummy_hash = self.hasher.hash(secrets.token_urlsafe())
        self.password_slots = BoundedSemaphore(2)
        self._key_use_lock = Lock()
        self._key_uses: dict[str, int] = {}
        with capture.write():
            _open_schema(capture.db)

    def needs_setup(self) -> bool:
        with self.capture.read() as db:
            return db.execute("SELECT NOT EXISTS (SELECT 1 FROM shared.accounts)").fetchone()[0]

    def _issue(
        self, purpose: str, owner: str, seconds: int, proof: str | None = None,
        *, key_id: str | None = None, name: str | None = None,
    ) -> str:
        token = secrets.token_urlsafe(32)
        db = self.capture.db
        now = int(time.time())
        db.execute("DELETE FROM shared.credentials WHERE expires <= ?", [now])
        db.execute("""
            INSERT INTO shared.credentials (digest, purpose, owner, expires, proof, id, name)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, [secret_digest(token), purpose, owner, now + seconds, proof, key_id, name])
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
            SELECT owner, proof, id, name, last_used
            FROM shared.credentials WHERE digest = ? AND purpose = ? AND expires > ?
        """, [secret_digest(token), purpose, int(time.time())]).fetchone()

    def create_first_admin(self, username: str, password: str) -> bool:
        """Create the first admin from configuration. False, changing nothing, once any account exists."""
        name = account_name(username)
        value = self._new_password(password)
        with self.capture.write():
            db = self.capture.db
            if db.execute("SELECT 1 FROM shared.accounts LIMIT 1").fetchone():
                return False
            db.execute("INSERT INTO shared.accounts VALUES (?, ?, ?)", [name, value, True])
            db.execute("DELETE FROM shared.credentials WHERE purpose = 'setup'")
        return True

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
            if not account:
                return None
            _, _, key_id, key_name, last_used = grant
            return Identity(grant[0], account[0], key_id, (key_name or "Unnamed key") if key_id else None, last_used)

    def mark_key_used(self, identity: Identity) -> None:
        key_id = identity.credential_id
        now = int(time.time())
        if key_id is None or (identity.last_used is not None and now - identity.last_used < _KEY_USE_INTERVAL):
            return
        with self._key_use_lock:
            seen = self._key_uses.get(key_id)
            if seen is not None and now - seen < _KEY_USE_INTERVAL:
                return
            try:
                with self.capture.write():
                    self.capture.db.execute("""
                        UPDATE shared.credentials SET last_used = ?
                        WHERE id = ? AND expires > ?
                    """, [now, key_id, now])
            except duckdb.Error:
                logger.exception("Could not save the assistant key's last use")
                return
            if len(self._key_uses) >= 4096:
                self._key_uses = {
                    key: stamp for key, stamp in self._key_uses.items() if now - stamp < _KEY_USE_INTERVAL
                }
            self._key_uses[key_id] = now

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
            return self._issue(CLI_TOKEN, claim[0], 30 * _DAY)

    def deployment(self, username: str, *, revoke: bool = False) -> str | None:
        name = account_name(username)
        with self.capture.write():
            self.capture.db.execute("DELETE FROM shared.credentials WHERE purpose = 'upload' AND owner = ?", [name])
            return None if revoke else self._issue("upload", name, NO_EXPIRY - int(time.time()))

    def deployments(self) -> list[str]:
        with self.capture.read() as db:
            return [row[0] for row in db.execute("""
                SELECT owner FROM shared.credentials WHERE purpose = 'upload' AND expires > ? ORDER BY owner
            """, [int(time.time())]).fetchall()]

    def issue_assistant_key(
        self, owner: str, name: str, purpose: str, *, browser_token: str | None = None,
    ) -> tuple[str, str]:
        """Create a separate key; only return its secret here."""
        if purpose not in ASSISTANT_KEYS:
            raise AccountError("Unknown key type.")
        name = name.strip()
        if not 1 <= len(name) <= 80 or not name.isprintable():
            raise AccountError("Enter a key name of 1 to 80 printable characters.")
        key_id = uuid4().hex
        with self.capture.write():
            db = self.capture.db
            if not db.execute("SELECT 1 FROM shared.accounts WHERE name = ?", [owner]).fetchone():
                raise AccountError("Sign in again.")
            if browser_token is not None:
                session = self._active(db, browser_token, "browser")
                if session is None or session[0] != owner:
                    raise AccountError("Sign in again.")
            count = db.execute("""
                SELECT count(*) FROM shared.credentials
                WHERE owner = ? AND purpose IN ('timing_key', 'content_key') AND expires > ?
            """, [owner, int(time.time())]).fetchone()[0]
            if count >= MAX_ASSISTANT_KEYS:
                raise AccountError(f"You can have up to {MAX_ASSISTANT_KEYS} keys. Revoke one before creating another.")
            token = self._issue(purpose, owner, 30 * _DAY, key_id=key_id, name=name)
        return key_id, token

    def assistant_keys(self, owner: str) -> list[AssistantKey]:
        with self.capture.read() as db:
            rows = db.execute("""
                SELECT id, coalesce(name, 'Unnamed key'), purpose, expires, last_used
                FROM shared.credentials WHERE owner = ? AND purpose IN ('timing_key', 'content_key') AND expires > ?
                ORDER BY expires DESC, id
            """, [owner, int(time.time())]).fetchall()
        return [AssistantKey(*row) for row in rows]

    def revoke_assistant_key(self, owner: str, key_id: str) -> str | None:
        with self.capture.write():
            row = self.capture.db.execute("""
                DELETE FROM shared.credentials WHERE owner = ? AND id = ? AND purpose IN ('timing_key', 'content_key')
                RETURNING name
            """, [owner, key_id]).fetchone()
        return (row[0] or "Unnamed key") if row else None

    def reset_restored_access(self) -> None:
        """An older evidence copy must not reactivate old accounts or grants."""
        with self.capture.write():
            self.capture.db.execute("""
                DELETE FROM shared.credentials;
                DELETE FROM shared.accounts WHERE NOT operator;
                UPDATE shared.accounts SET password_hash = '';
            """)
