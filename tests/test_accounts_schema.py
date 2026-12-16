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
    with duckdb.connect(data_dir / "evidence.duckdb") as connection:
        for statement in statements:
            connection.execute(statement)


def test_a_new_folder_is_stamped(tmp_path):
    key = team_with_keys(tmp_path)
    assert still_signed_in(tmp_path, key) == [(ACCOUNTS_VERSION,)]


def test_a_folder_from_before_the_stamp_keeps_its_accounts_and_keys(tmp_path):
    key = team_with_keys(tmp_path)
    edit(tmp_path, "DROP TABLE shared.schema_version")  # How Finchvox 0.0.19 left it.
    assert still_signed_in(tmp_path, key) == [(ACCOUNTS_VERSION,)]


@pytest.mark.parametrize("change", [
    "ALTER TABLE shared.accounts ADD COLUMN note VARCHAR",
    "UPDATE shared.schema_version SET version = 99",
    "DELETE FROM shared.schema_version",  # A stamp half written or removed by hand.
    "INSERT INTO shared.schema_version VALUES (1)",  # Two stamps.
])
def test_unknown_accounts_tables_are_refused_without_changes(tmp_path, change):
    team_with_keys(tmp_path)
    edit(tmp_path, change)
    with duckdb.connect(tmp_path / "evidence.duckdb", read_only=True) as connection:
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
    """A build at version 2 that adds a display name to accounts."""
    monkeypatch.setattr(shared_accounts, "ACCOUNTS_VERSION", 2)
    monkeypatch.setattr(shared_accounts, "_MIGRATIONS", {1: migration})
    monkeypatch.setattr(shared_accounts, "_TABLES", shared_accounts._TABLES.replace(
        "operator BOOLEAN NOT NULL", "operator BOOLEAN NOT NULL, display_name VARCHAR",
    ))


def test_a_migration_keeps_passwords_and_keys_working(tmp_path, monkeypatch):
    key = team_with_keys(tmp_path)
    newer_build(monkeypatch, ("ALTER TABLE shared.accounts ADD COLUMN display_name VARCHAR",))
    assert still_signed_in(tmp_path, key) == [(2,)]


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
    monkeypatch.setattr(shared_accounts, "ACCOUNTS_VERSION", 2)
    capture = DuckDBCapture(tmp_path)
    try:
        with pytest.raises(RecordingStoreMismatch, match="cannot migrate"):
            SharedAccounts(capture)
    finally:
        capture.close()
