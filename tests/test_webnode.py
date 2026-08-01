# Author: Tom Sapletta · https://tom.sapletta.com
# Part of the ifURI solution.

from __future__ import annotations

import json

import urirun
from urirun import v2
from urirun_connector_webnode import (
    browser_status,
    browser_tabs,
    connector_manifest,
    main,
    page_navigate,
    page_screenshot,
    urirun_bindings,
)
import urirun_connector_webnode.core as core

# Browser scope (whole-browser debugging)
R_LAUNCH = "webnode://browser/session/command/launch"
R_STATUS = "webnode://browser/session/query/status"
R_TABS = "webnode://browser/tabs/query/list"
R_TAB_OPEN = "webnode://browser/tab/command/open"
R_TAB_CLOSE = "webnode://browser/tab/command/close"
R_STOP = "webnode://browser/session/command/stop"
# Page scope (single-page debugging)
R_NAV = "webnode://page/command/navigate"
R_EVAL = "webnode://page/query/eval"
R_DOM = "webnode://page/query/dom"
R_TEXT = "webnode://page/query/text"
R_SHOT = "webnode://page/query/screenshot"
R_CLICK = "webnode://page/command/click"
R_TYPE = "webnode://page/command/type"
R_DOCTOR = "webnode://host/doctor/query/report"

ALL_ROUTES = {
    R_LAUNCH, R_STATUS, R_TABS, R_TAB_OPEN, R_TAB_CLOSE, R_STOP,
    R_NAV, R_EVAL, R_DOM, R_TEXT, R_SHOT, R_CLICK, R_TYPE, R_DOCTOR,
}


def test_bindings_cover_both_scopes() -> None:
    b = urirun_bindings()["bindings"]
    assert set(b) == ALL_ROUTES
    # both targets present
    assert any(k.startswith("webnode://browser/") for k in b)
    assert any(k.startswith("webnode://page/") for k in b)


def test_bindings_are_isolated_handlers() -> None:
    b = urirun_bindings()["bindings"]
    binding = b[R_SHOT]
    assert binding["adapter"] == "local-function-subprocess"
    assert binding["python"]["module"] == "urirun_connector_webnode.core"
    assert binding["python"]["export"] == "page_screenshot"
    assert "argv" not in binding
    json.dumps(urirun_bindings())  # serializable


def test_manifest_prose_plus_derived_routes() -> None:
    m = connector_manifest()
    assert m["id"] == "webnode"
    assert set(m["routes"]) == ALL_ROUTES
    assert m["uriSchemes"] == ["webnode"]
    assert m["summary"]


def test_cli_bindings_and_manifest(capsys) -> None:
    assert main(["bindings"]) == 0
    assert R_LAUNCH in json.loads(capsys.readouterr().out)["bindings"]
    assert main(["manifest"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == "webnode"


def test_status_unreachable_is_graceful(monkeypatch) -> None:
    # No browser debugger running: status returns ok with reachable=False, not an exception.
    def boom(path, **kw):
        raise OSError("connection refused")
    monkeypatch.setattr(core, "_cdp_http", boom)
    r = browser_status()
    assert r["ok"] is True
    assert r["reachable"] is False


def test_tabs_unreachable_fails(monkeypatch) -> None:
    def boom(path=None, **kw):
        raise OSError("connection refused")
    monkeypatch.setattr(core, "_cdp_targets", boom)
    r = browser_tabs()
    assert r["ok"] is False
    assert "unreachable" in r["error"]


def test_navigate_requires_url() -> None:
    assert page_navigate("")["ok"] is False


def test_navigate_no_page_target(monkeypatch) -> None:
    monkeypatch.setattr(core, "_cdp_pages", lambda: [])
    r = page_navigate("https://example.com")
    assert r["ok"] is False
    assert "no page target" in r["error"]


def test_pick_page_honors_target_env(monkeypatch) -> None:
    pages = [{"id": "AAA", "webSocketDebuggerUrl": "ws://x/AAA"},
             {"id": "BBB", "webSocketDebuggerUrl": "ws://x/BBB"}]
    monkeypatch.setattr(core, "_cdp_pages", lambda: pages)
    # explicit target param wins
    assert core._pick_page("BBB")["id"] == "BBB"
    # WEBNODE_TARGET env pins single-page mode
    monkeypatch.setenv("WEBNODE_TARGET", "AAA")
    assert core._pick_page()["id"] == "AAA"
    # unknown target → None
    monkeypatch.delenv("WEBNODE_TARGET", raising=False)
    assert core._pick_page("ZZZ") is None
    # no target → first/active page
    assert core._pick_page()["id"] == "AAA"


def test_navigate_executes_against_mocked_cdp(monkeypatch) -> None:
    page = {"id": "TAB1", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/TAB1"}
    monkeypatch.setattr(core, "_cdp_pages", lambda: [page])
    calls = []

    def fake_cmd(pg, method, params=None):
        calls.append((method, params))
        return {"result": {"frameId": "F1"}}

    monkeypatch.setattr(core, "_page_cmd", fake_cmd)
    r = page_navigate("https://example.com")
    assert r["ok"] is True
    assert r["url"] == "https://example.com"
    assert calls == [("Page.navigate", {"url": "https://example.com"})]


def test_screenshot_writes_png(monkeypatch, tmp_path) -> None:
    import base64
    page = {"id": "TAB1", "webSocketDebuggerUrl": "ws://x/TAB1"}
    monkeypatch.setattr(core, "_cdp_pages", lambda: [page])
    fake_png = base64.b64encode(b"\x89PNG_fake_data").decode()
    monkeypatch.setattr(core, "_page_cmd",
                        lambda pg, method, params=None: {"result": {"data": fake_png}})
    out = tmp_path / "shot.png"
    r = page_screenshot(output=str(out))
    assert r["ok"] is True
    assert r["kind"] == "screenshot"
    assert r["live"] is False
    assert out.read_bytes() == b"\x89PNG_fake_data"


def test_runtime_executes_from_compiled_registry(monkeypatch) -> None:
    # A serialized→compiled registry still runs end-to-end. The child has no browser
    # debugger, so status reports reachable=False (transport ok, action answers "no").
    monkeypatch.setenv("WEBNODE_CDP_PORT", "59999")  # nothing listening here
    registry = urirun.compile_registry(json.loads(json.dumps(urirun_bindings())))
    env = v2.run(
        R_STATUS,
        registry,
        payload={},
        mode="execute",
        policy=urirun.policy(allow=["webnode://*"]),
    )
    assert env["ok"] is True
    data = urirun.result_data(env)
    assert data["ok"] is True
    assert data["reachable"] is False
