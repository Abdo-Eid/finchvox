import json
import re
import time
import tomllib
from contextlib import closing
from types import SimpleNamespace

from fastapi.testclient import TestClient

from finchvox import shared_accounts
from finchvox.server import UnifiedServer
from finchvox.shared_routes import _assistant_setup
from tests.auth_helpers import OPERATOR, client_for, issued

PAGE = "/settings/assistants"
STATUS = PAGE + "/status"


def _form_id(browser):
    match = re.search(r'name="form_id" value="([0-9a-f]{32})"', browser.get(PAGE).text)
    assert match
    return match[1]


def _create(browser, name, access, client="script"):
    response = browser.post(PAGE, data={
        "action": "create", "name": name, "access": access, "client": client, "form_id": _form_id(browser),
    })
    assert response.status_code == 200, response.text
    match = re.search(r'data-assistant-key="([0-9a-f]{32})"', response.text)
    assert match, response.text
    return match[1], issued(response.text)


def test_named_keys_coexist_show_first_use_and_revoke_individually(tmp_path):
    server = UnifiedServer(data_dir=tmp_path)
    with client_for(server, credential=None) as browser, closing(TestClient(server.app, base_url=server.origin)) as api:
        a_id, key_a = _create(browser, "<First script>", "numbers")
        b_id, key_b = _create(browser, "Second script", "numbers")
        assert a_id != b_id and key_a != key_b
        page = browser.get(PAGE).text
        assert "&lt;First script&gt;" in page and "Second script" in page
        assert key_a not in page and key_b not in page
        assert browser.get(STATUS, params={"key_id": a_id}).json()["last_used"] is None
        a = {"Authorization": f"Bearer {key_a}"}
        b = {"Authorization": f"Bearer {key_b}"}
        assert api.get("/api/v1/catalog", headers=a).status_code == 200
        first = browser.get(STATUS, params={"key_id": a_id}).json()["last_used"]
        assert isinstance(first, int)
        assert browser.get(STATUS, params={"key_id": b_id}).json()["last_used"] is None
        assert api.get("/api/v1/catalog", headers=b).status_code == 200
        assert api.get(STATUS, params={"key_id": b_id}, headers=b).status_code == 401
        assert browser.post(PAGE, data={"action": "revoke", "key_id": a_id}).is_success
        assert api.get("/api/v1/catalog", headers=a).status_code == 401
        assert api.get("/api/v1/catalog", headers=b).status_code == 200
        assert browser.get(STATUS, params={"key_id": a_id}).status_code == 404


def test_assistant_limit_counts_both_kinds_and_needs_an_explicit_choice(tmp_path):
    server = UnifiedServer(data_dir=tmp_path)
    with client_for(server, credential=None) as browser:
        # The fixture issues a timing key for helper methods, leaving nine slots.
        for index in range(9):
            server.accounts.issue_assistant_key(OPERATOR, f"Test {index}", "content_key" if index % 2 else "timing_key")
        form_id = _form_id(browser)
        response = browser.post(PAGE, data={"action": "create", "name": "Over limit", "access": "everything",
                                           "client": "codex", "form_id": form_id})
        assert response.status_code == 400 and "10" in response.text
        response = browser.post(PAGE, data={"action": "create", "name": "No scope", "client": "script",
                                           "form_id": _form_id(browser)})
        assert response.status_code == 422
        # A refused form can be sent again once a slot is free.
        browser.post(PAGE, data={"action": "revoke", "key_id": server.accounts.assistant_keys(OPERATOR)[0].id})
        response = browser.post(PAGE, data={"action": "create", "name": "Over limit", "access": "everything",
                                           "client": "codex", "form_id": form_id})
        assert response.status_code == 200, response.text


def test_refreshing_the_new_key_page_does_not_create_another_key(tmp_path):
    server = UnifiedServer(data_dir=tmp_path)
    with client_for(server, credential=None) as browser:
        form = {"action": "create", "name": "Claude Code", "access": "numbers", "client": "claude",
                "form_id": _form_id(browser)}
        before = len(server.accounts.assistant_keys(OPERATOR))
        assert browser.post(PAGE, data=form).status_code == 200
        again = browser.post(PAGE, data=form)
        assert again.status_code == 409 and "already created a key" in again.text
        assert len(server.accounts.assistant_keys(OPERATOR)) == before + 1


def test_first_use_is_saved_and_repeat_use_is_throttled(tmp_path, monkeypatch):
    server = UnifiedServer(data_dir=tmp_path)
    with client_for(server, credential=None):
        accounts = server.accounts
        key_id, token = accounts.issue_assistant_key(OPERATOR, "Usage check", "content_key")
        stamp = int(time.time())
        now = stamp
        monkeypatch.setattr(shared_accounts, "time", SimpleNamespace(time=lambda: now))
        identity = accounts.identify(token, "content_key")
        accounts.mark_key_used(identity)

        def last_used():
            return next(key.last_used for key in accounts.assistant_keys(OPERATOR) if key.id == key_id)

        assert last_used() == stamp
        now += 55
        accounts.mark_key_used(identity)
        assert last_used() == stamp
        now += 5
        accounts.mark_key_used(accounts.identify(token, "content_key"))
        assert last_used() == stamp + 60


def test_client_blocks_preserve_the_selected_origin_and_key():
    origin = "http://127.0.0.1:34917"
    token = "invented"
    claude = _assistant_setup("claude", origin, token)
    opencode = _assistant_setup("opencode", origin, token)
    codex = _assistant_setup("codex", origin, token)
    assert f'"url": "{origin}/mcp"' in claude["block"]
    assert "Bearer invented" in claude["block"]
    # The layout tested with OpenCode 2.6.1, with the key in its own settings file.
    assert json.loads(opencode["block"]) == {"mcp": {"servers": {"finchvox": {
        "type": "remote", "url": f"{origin}/mcp", "headers": {"Authorization": "Bearer invented"}, "oauth": False,
    }}}}
    settings = tomllib.loads(codex["block"])["mcp_servers"]["finchvox"]
    assert settings["url"] == f"{origin}/mcp"
    assert settings["http_headers"] == {"Authorization": "Bearer invented"}
