"""`finchvox sessions` reads saved calls offline and writes the same ZIP as the replay page."""

import io
import json
import zipfile

import pytest

from finchvox.cli import main
from finchvox.server import UnifiedServer
from tests.auth_helpers import client_for
from tests.test_session_upload import create_valid_zip

SPANS = [{"name": "agent_turn", "span_id_hex": "a1", "start_time_unix_nano": "1796893200000000000",
          "end_time_unix_nano": "1796893201000000000"}]


def zip_members(data: bytes | str) -> dict[str, bytes]:
    with zipfile.ZipFile(data if isinstance(data, str) else io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


@pytest.fixture
def saved_call(tmp_path):
    data_dir = tmp_path / "data"
    with client_for(UnifiedServer(data_dir=data_dir)) as client:
        upload = client.post("/api/sessions/upload", files={"file": ("call.zip", create_valid_zip("cli-call", SPANS))})
        assert upload.status_code == 200, upload.text
        session_id = client.get("/api/sessions").json()["sessions"][0]["session_id"]
        browser_zip = client.get(f"/api/sessions/{session_id}/download").content
    return data_dir, session_id, browser_zip


def test_export_matches_the_browser_download_and_imports_again(tmp_path, saved_call, capsys):
    data_dir, session_id, browser_zip = saved_call

    main(["sessions", "list", "--data-dir", str(data_dir)])
    assert session_id in capsys.readouterr().out

    main(["sessions", "export", "--all", "--data-dir", str(data_dir), "--output", str(tmp_path / "out")])
    exported = tmp_path / "out" / f"finchvox_session_{session_id}.zip"
    assert capsys.readouterr().out.strip() == str(exported)
    # Byte for byte the same members: the browser route must not add Finchvox's
    # derived `_normalized` field to the stored spans before writing the ZIP.
    assert zip_members(str(exported)) == zip_members(browser_zip)
    assert b"_normalized" not in b"".join(zip_members(browser_zip).values())
    assert not list((tmp_path / "out").glob("*.partial"))

    audit = [json.loads(line) for path in (data_dir / "audit").glob("*.jsonl")
             for line in path.read_text(encoding="utf-8").splitlines()]
    assert {"identity": "offline-cli", "action": "zip_download", "call_id": session_id} in [
        {key: entry[key] for key in ("identity", "action", "call_id")} for entry in audit
    ]

    with client_for(UnifiedServer(data_dir=tmp_path / "fresh")) as client:
        upload = client.post("/api/sessions/upload", files={"file": ("call.zip", exported.read_bytes())})
        assert upload.status_code == 200, upload.text
        assert [s["session_id"] for s in client.get("/api/sessions").json()["sessions"]] == [session_id]


def test_export_needs_names_and_reports_unknown_calls(tmp_path, saved_call, capsys):
    data_dir, session_id, _ = saved_call
    with pytest.raises(SystemExit, match="Name the calls to export, or use --all"):
        main(["sessions", "export", "--data-dir", str(data_dir)])
    with pytest.raises(SystemExit, match="Not found: no-such-call"):
        main(["sessions", "export", session_id, "no-such-call", "--data-dir", str(data_dir),
              "--output", str(tmp_path / "out")])
    # The known call is still written before the command reports the missing one.
    assert (tmp_path / "out" / f"finchvox_session_{session_id}.zip").is_file()
