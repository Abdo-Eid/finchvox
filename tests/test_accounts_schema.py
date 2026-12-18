"""The accounts schema is stamped and migrated in place, never rebuilt."""

import duckdb
import pytest

from finchvox import shared_accounts
from finchvox.duckdb_capture import DuckDBCapture
from finchvox.recording_store import RecordingStoreMismatch
from finchvox.shared_accounts import ACCOUNTS_VERSION, SharedAccounts

PASSWORD = "a long synthetic password"


def team_with_keys(data_dir):
    """An admin and an upload key, like a folder after its first start. Returns the key."""
    capture = DuckDBCapture(data_dir)
    try:
        accounts = SharedAccounts(capture)
        accounts.redeem("setup", accounts.setup_code(), "owner", PASSWORD)
        return accounts.deployment("worker")
    finally:
        capture.close()


def still_signed_in(data_dir, upload_key):
    capture = DuckDBCapture(data_dir)
    try:
        accounts = SharedAccounts(capture)
        assert accounts.login("owner", PASSWORD)
        assert accounts.identify(upload_key, "upload").name == "worker"
        with capture.read() as db:
            return db.execute("SELECT version FROM shared.schema_version").fetchall()
    finally:
        capture.close()


def edit(data_dir, *statements):
    with duckdb.connect(data_dir / "finchvox.duckdb") as connection:
        for statement in statements:
            connection.execute(statement)


def test_a_new_folder_is_stamped(tmp_path):
    key = team_with_keys(tmp_path)
    assert still_signed_in(tmp_path, key) == [(ACCOUNTS_VERSION,)]


@pytest.mark.parametrize("change", [
    "DROP TABLE shared.schema_version",  # Unstamped, as Finchvox 0.0.19 left it.
    "ALTER TABLE shared.accounts ADD COLUMN note VARCHAR",
    "UPDATE shared.schema_version SET version = 99",
    "DELETE FROM shared.schema_version",  # A stamp half written or removed by hand.
    "INSERT INTO shared.schema_version VALUES (1)",  # Two stamps.
])
def test_unknown_accounts_tables_are_refused_without_changes(tmp_path, change):
    team_with_keys(tmp_path)
    edit(tmp_path, change)
    with duckdb.connect(tmp_path / "finchvox.duckdb", read_only=True) as connection:
        before = connection.execute("SELECT * FROM shared.accounts").fetchall()
    capture = DuckDBCapture(tmp_path)
    try:
        with pytest.raises(RecordingStoreMismatch, match="Nothing was changed"):
            SharedAccounts(capture)
        with capture.read() as db:
            assert db.execute("SELECT * FROM shared.accounts").fetchall() == before
    finally:
        capture.close()


def newer_build(monkeypatch, migration):
    """A future build that adds a display name to accounts."""
    monkeypatch.setattr(shared_accounts, "ACCOUNTS_VERSION", ACCOUNTS_VERSION + 1)
    monkeypatch.setattr(shared_accounts, "_MIGRATIONS", {**shared_accounts._MIGRATIONS, ACCOUNTS_VERSION: migration})
    monkeypatch.setattr(shared_accounts, "_TABLES", shared_accounts._TABLES.replace(
        "operator BOOLEAN NOT NULL", "operator BOOLEAN NOT NULL, display_name VARCHAR",
    ))


def test_a_migration_keeps_passwords_and_keys_working(tmp_path, monkeypatch):
    key = team_with_keys(tmp_path)
    newer_build(monkeypatch, ("ALTER TABLE shared.accounts ADD COLUMN display_name VARCHAR",))
    assert still_signed_in(tmp_path, key) == [(ACCOUNTS_VERSION + 1,)]


def test_a_failed_migration_leaves_the_previous_version(tmp_path, monkeypatch):
    key = team_with_keys(tmp_path)
    with monkeypatch.context() as patch:
        newer_build(patch, (
            "ALTER TABLE shared.accounts ADD COLUMN display_name VARCHAR",
            "SELECT error('stopped during the migration')",
        ))
        capture = DuckDBCapture(tmp_path)
        try:
            with pytest.raises(duckdb.Error, match="stopped during the migration"):
                SharedAccounts(capture)
        finally:
            capture.close()
    assert still_signed_in(tmp_path, key) == [(ACCOUNTS_VERSION,)]


def test_a_missing_migration_is_refused(tmp_path, monkeypatch):
    team_with_keys(tmp_path)
    monkeypatch.setattr(shared_accounts, "ACCOUNTS_VERSION", ACCOUNTS_VERSION + 1)
    capture = DuckDBCapture(tmp_path)
    try:
        with pytest.raises(RecordingStoreMismatch, match="cannot migrate"):
            SharedAccounts(capture)
    finally:
        capture.close()


def test_version_one_sessions_and_keys_survive_the_upgrade(tmp_path):
    capture = DuckDBCapture(tmp_path)
    try:
        accounts = SharedAccounts(capture)
        accounts.create_first_admin("owner", PASSWORD)
        browser = accounts.login("owner", PASSWORD)
        _, timing = accounts.issue_assistant_key("owner", "Legacy timing", shared_accounts.TIMING_KEY)
        _, content = accounts.issue_assistant_key("owner", "Legacy content", shared_accounts.CONTENT_KEY)
        upload = accounts.deployment("worker")
        cli = accounts.cli_exchange(*cli_code(accounts, browser))
    finally:
        capture.close()
    # Recreate version one exactly as 0.0.20 stored it: no id, name or last_used
    # columns, the old purpose names, and an upload key that expires after a year.
    edit(tmp_path, "ALTER TABLE shared.credentials DROP COLUMN last_used",
         "ALTER TABLE shared.credentials DROP COLUMN name", "ALTER TABLE shared.credentials DROP COLUMN id",
         "UPDATE shared.credentials SET purpose = 'script' WHERE purpose = 'timing_key'",
         "UPDATE shared.credentials SET purpose = 'reader' WHERE purpose = 'content_key'",
         "UPDATE shared.credentials SET purpose = 'timing' WHERE purpose = 'cli'",
         "UPDATE shared.credentials SET expires = epoch(now())::BIGINT + 86400 WHERE purpose = 'upload'",
         "UPDATE shared.schema_version SET version = 1")
    capture = DuckDBCapture(tmp_path)
    try:
        accounts = SharedAccounts(capture)
        assert accounts.identify(browser, "browser").operator
        assert accounts.login("owner", PASSWORD)
        assert accounts.identify(cli, shared_accounts.CLI_TOKEN).name == "owner"
        assert accounts.identify(upload, "upload").name == "worker"
        with capture.read() as db:
            assert db.execute("SELECT expires FROM shared.credentials WHERE purpose = 'upload'").fetchone() == (
                shared_accounts.NO_EXPIRY,
            )
            assert not db.execute(
                "SELECT 1 FROM shared.credentials WHERE purpose IN ('script', 'reader', 'timing')"
            ).fetchone()
        keys = {key.purpose: key for key in accounts.assistant_keys("owner")}
        timing_key, content_key = keys[shared_accounts.TIMING_KEY], keys[shared_accounts.CONTENT_KEY]
        assert timing_key.name == content_key.name == "Unnamed key"
        assert timing_key.id == accounts.identify(timing, shared_accounts.TIMING_KEY).credential_id
        assert content_key.id == accounts.identify(content, shared_accounts.CONTENT_KEY).credential_id
        assert timing_key.id != content_key.id
        accounts.revoke_assistant_key("owner", timing_key.id)
        assert accounts.identify(timing, shared_accounts.TIMING_KEY) is None
        assert accounts.identify(content, shared_accounts.CONTENT_KEY) is not None
    finally:
        capture.close()


def cli_code(accounts, browser):
    verifier = "v" * 43
    return accounts.cli_code(browser, shared_accounts.proof_challenge(verifier)), verifier


def test_an_upload_key_does_not_expire(tmp_path):
    key = team_with_keys(tmp_path)
    with duckdb.connect(tmp_path / "finchvox.duckdb", read_only=True) as connection:
        assert connection.execute("SELECT expires FROM shared.credentials WHERE purpose = 'upload'").fetchone() == (
            shared_accounts.NO_EXPIRY,
        )
    assert still_signed_in(tmp_path, key)
