# Author: Tom Sapletta · https://tom.sapletta.com
# Part of the ifURI solution.

"""Webnode connector for urirun — control a browser through its DevTools debugger.

A "webnode" is a running browser exposed over the Chrome DevTools Protocol (CDP).
Two scopes mirror the two debugging modes:

* ``webnode://browser/...`` — **whole-browser** mode. Talks to the browser-level
  debugger (the ``--remote-debugging-port`` endpoint) to manage every tab/target:
  launch, list tabs, open/close tabs, status, stop.

* ``webnode://page/...`` — **single-page** mode. Drives one page/tab: navigate,
  evaluate JS, read DOM/text, screenshot, click, type. The page is selected by the
  ``target`` parameter, else ``WEBNODE_TARGET`` env, else the active (first) page.

Which mode you use depends on what debugging the browser exposes:
- Launch Chrome/Chromium/Brave/Edge with ``--remote-debugging-port=9222`` for
  whole-browser control of every tab.
- Pin ``WEBNODE_TARGET=<targetId>`` (a single tab's id) to scope page ops to exactly
  one page — useful when you only want to drive a specific page, not the whole browser.

The CDP client is pure stdlib (HTTP for target discovery + a minimal WebSocket for
JSON-RPC commands); no playwright/selenium dependency. All routes are
``isolated=True`` so bindings stay registry-portable.

Env:
  WEBNODE_CDP_PORT   debugger port (default 9222)
  WEBNODE_CDP_HOST   debugger host (default 127.0.0.1)
  WEBNODE_TARGET     pin page-scope ops to this targetId (single-page mode)
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import urllib.parse
import urllib.request
from typing import Any

import urirun

from . import _urirun_compat

CONNECTOR_ID = "webnode"
# Two scopes share one connector id (one handler registry): the URI target encodes
# the debugging mode — "browser" for whole-browser control, "page" for a single tab.
BROWSER = _urirun_compat.connector(CONNECTOR_ID, scheme="webnode", target="browser",
                           meta={"label": "Whole browser (all tabs)"})
PAGE = _urirun_compat.connector(CONNECTOR_ID, scheme="webnode", target="page",
                        meta={"label": "Single page (one tab)"})

_CHROME_BINS = (
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
    "chrome", "brave-browser", "microsoft-edge",
)


# --- config helpers ---------------------------------------------------------

def _cdp_host() -> str:
    return os.environ.get("WEBNODE_CDP_HOST", "127.0.0.1")


def _cdp_port() -> int:
    try:
        return int(os.environ.get("WEBNODE_CDP_PORT") or os.environ.get("CDP_PORT") or 9222)
    except (TypeError, ValueError):
        return 9222


def _cdp_base() -> str:
    return f"http://{_cdp_host()}:{_cdp_port()}"


def _browser_bin(name: str = "") -> str | None:
    names = (name,) if name else _CHROME_BINS
    for candidate in names:
        if candidate:
            found = shutil.which(candidate)
            if found:
                return found
    return None


# --- CDP HTTP discovery -----------------------------------------------------

def _cdp_http(path: str, *, timeout: float = 5.0) -> Any:
    req = urllib.request.Request(_cdp_base() + path)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read() or "{}")


def _cdp_targets() -> list[dict]:
    """All CDP targets (tabs, workers, etc.) from the browser-level debugger."""
    data = _cdp_http("/json")
    return data if isinstance(data, list) else []


def _cdp_pages() -> list[dict]:
    return [t for t in _cdp_targets() if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]


def _pick_page(target: str = "") -> dict | None:
    """Select the page for single-page mode: explicit target id, else WEBNODE_TARGET, else first page."""
    wanted = (target or os.environ.get("WEBNODE_TARGET") or "").strip()
    pages = _cdp_pages()
    if wanted:
        for page in pages:
            if page.get("id") == wanted or page.get("targetId") == wanted:
                return page
        return None
    return pages[0] if pages else None


# --- CDP WebSocket JSON-RPC (stdlib only) -----------------------------------

def _cdp_ws(ws_url: str, messages: list[dict], *, timeout: float = 8.0) -> list[dict]:
    """Send JSON-RPC messages over a CDP target's WebSocket, collect matching replies."""
    u = urllib.parse.urlparse(ws_url)
    port = u.port or _cdp_port()
    sock = socket.create_connection((u.hostname, port), timeout=timeout)
    sock.settimeout(timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall(
        (
            f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode()
    )
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk

    def send(text: str) -> None:
        payload = text.encode()
        mask, header, n = os.urandom(4), bytearray([0x81]), len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        header += mask
        sock.sendall(bytes(header) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def rd(n: int) -> bytes | None:
        out = b""
        while len(out) < n:
            chunk = sock.recv(n - len(out))
            if not chunk:
                return None
            out += chunk
        return out

    def recv() -> str | None:
        head = rd(2)
        if not head:
            return None
        ln = head[1] & 0x7F
        if ln == 126:
            ln = struct.unpack(">H", rd(2))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", rd(8))[0]
        return (rd(ln) or b"").decode("utf-8", "replace")

    replies: list[dict] = []
    try:
        for msg in messages:
            send(json.dumps(msg))
            while True:
                data = recv()
                if data is None:
                    break
                obj = json.loads(data)
                if obj.get("id") == msg["id"]:
                    replies.append(obj)
                    break
    finally:
        sock.close()
    return replies


def _page_cmd(page: dict, method: str, params: dict | None = None) -> dict:
    """Run one CDP command against a page target, return the reply object."""
    res = _cdp_ws(page["webSocketDebuggerUrl"], [{"id": 1, "method": method, "params": params or {}}])
    return res[0] if res else {}


def _eval_js(page: dict, expression: str, *, await_promise: bool = True) -> dict:
    """Runtime.evaluate helper returning {'ok', 'value'|'error'}."""
    reply = _page_cmd(page, "Runtime.evaluate", {
        "expression": expression,
        "returnByValue": True,
        "awaitPromise": await_promise,
    })
    result = reply.get("result", {})
    if "exceptionDetails" in result:
        exc = result["exceptionDetails"]
        return {"ok": False, "error": exc.get("text") or "evaluation error", "details": exc}
    value = result.get("result", {}).get("value")
    return {"ok": True, "value": value}


# === BROWSER scope (whole-browser debugging) ================================

@BROWSER.handler("session/command/launch", isolated=True,
              meta={"label": "Launch a browser with remote debugging"})
def browser_launch(browser: str = "", url: str = "about:blank", headless: bool = False) -> dict[str, Any]:
    """Launch a Chrome-family browser with --remote-debugging-port so it becomes a webnode."""
    binpath = _browser_bin(browser)
    if not binpath:
        return urirun.fail(
            f"no Chrome-family browser found (tried: {browser or ', '.join(_CHROME_BINS)})",
            connector=CONNECTOR_ID)
    port = _cdp_port()
    profile = os.environ.get("WEBNODE_PROFILE_DIR", "/tmp/urirun-webnode-profile")
    args = [binpath, f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check"]
    if headless:
        args.append("--headless=new")
    args.append(url)
    try:
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        return urirun.fail(f"failed to launch browser: {exc}", connector=CONNECTOR_ID)
    return urirun.ok(connector=CONNECTOR_ID, action="browser_launch", pid=proc.pid,
                     debugPort=port, browser=binpath, url=url, headless=headless,
                     hint=f"webnode ready on {_cdp_base()} (give it ~1s to come up)")


@BROWSER.handler("session/query/status", isolated=True,
              meta={"label": "Query webnode (browser debugger) status"})
def browser_status() -> dict[str, Any]:
    """Report whether a debuggable browser is reachable, with its version and tab count."""
    try:
        version = _cdp_http("/json/version")
    except Exception as exc:  # noqa: BLE001 - unreachable debugger is a normal "no" answer
        return urirun.ok(connector=CONNECTOR_ID, reachable=False, endpoint=_cdp_base(),
                         error=str(exc))
    try:
        pages = _cdp_pages()
    except Exception:  # noqa: BLE001
        pages = []
    return urirun.ok(connector=CONNECTOR_ID, reachable=True, endpoint=_cdp_base(),
                     browser=version.get("Browser"),
                     protocolVersion=version.get("Protocol-Version"),
                     userAgent=version.get("User-Agent"), pageCount=len(pages))


@BROWSER.handler("tabs/query/list", isolated=True,
              meta={"label": "List browser tabs/targets"})
def browser_tabs() -> dict[str, Any]:
    """List all open page targets (tabs) in the webnode browser."""
    try:
        targets = _cdp_targets()
    except Exception as exc:  # noqa: BLE001
        return urirun.fail(f"debugger unreachable at {_cdp_base()}: {exc}", connector=CONNECTOR_ID)
    tabs = [{"id": t.get("id"), "type": t.get("type"), "title": t.get("title"),
             "url": t.get("url")} for t in targets if t.get("type") == "page"]
    return urirun.ok(connector=CONNECTOR_ID, tabs=tabs, count=len(tabs), endpoint=_cdp_base())


@BROWSER.handler("tab/command/open", isolated=True,
              meta={"label": "Open a new browser tab"})
def browser_tab_open(url: str = "about:blank") -> dict[str, Any]:
    """Open a new tab at url (CDP HTTP /json/new)."""
    try:
        # /json/new?{url} — CDP expects the URL as the query string
        target = _cdp_http("/json/new?" + urllib.parse.quote(url, safe=""))
    except Exception as exc:  # noqa: BLE001
        return urirun.fail(f"could not open tab: {exc}", connector=CONNECTOR_ID)
    return urirun.ok(connector=CONNECTOR_ID, action="tab_open",
                     id=target.get("id"), url=target.get("url", url),
                     title=target.get("title"))


@BROWSER.handler("tab/command/close", isolated=True,
              meta={"label": "Close a browser tab"})
def browser_tab_close(target: str = "") -> dict[str, Any]:
    """Close a tab by its target id (CDP HTTP /json/close/{id})."""
    if not target:
        return urirun.fail("target (tab id) is required", connector=CONNECTOR_ID)
    try:
        req = urllib.request.Request(_cdp_base() + "/json/close/" + urllib.parse.quote(target))
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = resp.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return urirun.fail(f"could not close tab {target}: {exc}", connector=CONNECTOR_ID)
    return urirun.ok(connector=CONNECTOR_ID, action="tab_close", target=target, result=body.strip())


@BROWSER.handler("session/command/stop", isolated=True,
              meta={"label": "Stop the webnode browser"})
def browser_stop(pid: int = 0) -> dict[str, Any]:
    """Stop a launched browser by PID (from browser_launch). Without pid, this is a no-op report."""
    if not pid:
        return urirun.fail("pid is required (returned by browser_launch)", connector=CONNECTOR_ID)
    try:
        os.kill(pid, 15)  # SIGTERM
    except ProcessLookupError:
        return urirun.ok(connector=CONNECTOR_ID, action="browser_stop", pid=pid, alreadyStopped=True)
    except OSError as exc:
        return urirun.fail(f"could not stop pid {pid}: {exc}", connector=CONNECTOR_ID)
    return urirun.ok(connector=CONNECTOR_ID, action="browser_stop", pid=pid, stopped=True)


# === PAGE scope (single-page debugging) =====================================

@PAGE.handler("command/navigate", isolated=True,
              meta={"label": "Navigate the page to a URL"})
def page_navigate(url: str = "", target: str = "") -> dict[str, Any]:
    """Navigate the selected page to url (Page.navigate)."""
    if not url:
        return urirun.fail("url is required", connector=CONNECTOR_ID)
    page = _pick_page(target)
    if not page:
        return urirun.fail("no page target (launch a webnode browser first)", connector=CONNECTOR_ID)
    reply = _page_cmd(page, "Page.navigate", {"url": url})
    err = reply.get("result", {}).get("errorText")
    if err:
        return urirun.fail(f"navigate failed: {err}", connector=CONNECTOR_ID, url=url)
    return urirun.ok(connector=CONNECTOR_ID, action="navigate", url=url,
                     frameId=reply.get("result", {}).get("frameId"), target=page.get("id"))


@PAGE.handler("query/eval", isolated=True,
              meta={"label": "Evaluate JavaScript in the page"})
def page_eval(expression: str = "", target: str = "") -> dict[str, Any]:
    """Evaluate a JS expression in the page and return its value (Runtime.evaluate)."""
    if not expression:
        return urirun.fail("expression is required", connector=CONNECTOR_ID)
    page = _pick_page(target)
    if not page:
        return urirun.fail("no page target (launch a webnode browser first)", connector=CONNECTOR_ID)
    out = _eval_js(page, expression)
    if not out["ok"]:
        return urirun.fail(out["error"], connector=CONNECTOR_ID, expression=expression)
    return urirun.ok(connector=CONNECTOR_ID, action="eval", value=out["value"], target=page.get("id"))


@PAGE.handler("query/dom", isolated=True,
              meta={"label": "Get the page HTML/DOM"})
def page_dom(max: int = 200000, target: str = "") -> dict[str, Any]:
    """Return the page's outer HTML (truncated to max chars)."""
    page = _pick_page(target)
    if not page:
        return urirun.fail("no page target (launch a webnode browser first)", connector=CONNECTOR_ID)
    out = _eval_js(page, "document.documentElement.outerHTML")
    if not out["ok"]:
        return urirun.fail(out["error"], connector=CONNECTOR_ID)
    html = out["value"] or ""
    truncated = len(html) > max
    return urirun.ok(connector=CONNECTOR_ID, action="dom", html=html[:max],
                     length=len(html), truncated=truncated, target=page.get("id"))


@PAGE.handler("query/text", isolated=True,
              meta={"label": "Get the page visible text"})
def page_text(max: int = 20000, target: str = "") -> dict[str, Any]:
    """Return the page's visible innerText (truncated to max chars)."""
    page = _pick_page(target)
    if not page:
        return urirun.fail("no page target (launch a webnode browser first)", connector=CONNECTOR_ID)
    out = _eval_js(page, "document.body ? document.body.innerText : ''")
    if not out["ok"]:
        return urirun.fail(out["error"], connector=CONNECTOR_ID)
    text = out["value"] or ""
    return urirun.ok(connector=CONNECTOR_ID, action="text", text=text[:max],
                     length=len(text), truncated=len(text) > max, target=page.get("id"))


@PAGE.handler("query/screenshot", isolated=True,
              meta={"label": "Capture the page as a PNG"})
def page_screenshot(output: str = "webnode-page.png", target: str = "") -> dict[str, Any]:
    """Capture the page to a PNG file (Page.captureScreenshot)."""
    if not output:
        return urirun.fail("output is required", connector=CONNECTOR_ID)
    page = _pick_page(target)
    if not page:
        return urirun.fail("no page target (launch a webnode browser first)", connector=CONNECTOR_ID)
    reply = _page_cmd(page, "Page.captureScreenshot", {"format": "png"})
    data_b64 = reply.get("result", {}).get("data")
    if not data_b64:
        return urirun.fail("no screenshot data returned", connector=CONNECTOR_ID)
    try:
        with open(output, "wb") as fh:
            fh.write(base64.b64decode(data_b64))
        size = os.path.getsize(output)
    except OSError as exc:
        return urirun.fail(f"could not write screenshot: {exc}", connector=CONNECTOR_ID)
    result = urirun.ok(connector=CONNECTOR_ID, action="screenshot", output=output,
                       bytes=size, target=page.get("id"))
    return urirun.tag(result, "screenshot")


@PAGE.handler("command/click", isolated=True,
              meta={"label": "Click an element by CSS selector"})
def page_click(selector: str = "", target: str = "") -> dict[str, Any]:
    """Click the first element matching a CSS selector (via JS .click())."""
    if not selector:
        return urirun.fail("selector is required", connector=CONNECTOR_ID)
    page = _pick_page(target)
    if not page:
        return urirun.fail("no page target (launch a webnode browser first)", connector=CONNECTOR_ID)
    expr = (
        "(() => { const el = document.querySelector(" + json.dumps(selector) + ");"
        " if (!el) return {clicked:false}; el.click(); return {clicked:true,"
        " tag: el.tagName, text: (el.innerText||'').slice(0,80)}; })()"
    )
    out = _eval_js(page, expr)
    if not out["ok"]:
        return urirun.fail(out["error"], connector=CONNECTOR_ID, selector=selector)
    value = out["value"] or {}
    if not value.get("clicked"):
        return urirun.fail(f"no element matched selector {selector!r}", connector=CONNECTOR_ID)
    return urirun.ok(connector=CONNECTOR_ID, action="click", selector=selector,
                     tag=value.get("tag"), text=value.get("text"), target=page.get("id"))


@PAGE.handler("command/type", isolated=True,
              meta={"label": "Type text into an element"})
def page_type(selector: str = "", text: str = "", target: str = "") -> dict[str, Any]:
    """Set the value of an input/textarea matched by selector and fire input/change events."""
    if not selector:
        return urirun.fail("selector is required", connector=CONNECTOR_ID)
    page = _pick_page(target)
    if not page:
        return urirun.fail("no page target (launch a webnode browser first)", connector=CONNECTOR_ID)
    expr = (
        "(() => { const el = document.querySelector(" + json.dumps(selector) + ");"
        " if (!el) return {typed:false}; el.focus(); el.value = " + json.dumps(text) + ";"
        " el.dispatchEvent(new Event('input',{bubbles:true}));"
        " el.dispatchEvent(new Event('change',{bubbles:true}));"
        " return {typed:true, tag: el.tagName}; })()"
    )
    out = _eval_js(page, expr)
    if not out["ok"]:
        return urirun.fail(out["error"], connector=CONNECTOR_ID, selector=selector)
    value = out["value"] or {}
    if not value.get("typed"):
        return urirun.fail(f"no element matched selector {selector!r}", connector=CONNECTOR_ID)
    return urirun.ok(connector=CONNECTOR_ID, action="type", selector=selector,
                     length=len(text), tag=value.get("tag"), target=page.get("id"))


# --- authoring surface: bindings / manifest / CLI --------------------------

def urirun_bindings() -> dict[str, Any]:
    """Serializable v2 bindings (entry point: urirun.bindings)."""
    return BROWSER.bindings()

@BROWSER.handler("webnode://host/doctor/query/report", isolated=True, meta={"label": "Connector readiness report"})
def doctor() -> dict[str, Any]:
    """Return a safe, read-only connector readiness report for CI smoke tests."""
    return {
        "ok": True,
        "connector": CONNECTOR_ID,
        "version": _connector_version(),
        "status": "ready",
    }


def _connector_version() -> str:
    try:
        from importlib.metadata import version

        return version("urirun-connector-webnode")
    except Exception:
        return "0.1.0"


def connector_manifest() -> dict[str, Any]:
    """Full manifest: prose + routes derived from handlers."""
    return BROWSER.manifest(_urirun_compat.load_manifest(__package__))


def main(argv: list[str] | None = None) -> int:
    """Console-script entry point."""
    return BROWSER.cli(argv, manifest_prose=_urirun_compat.load_manifest(__package__))


if __name__ == "__main__":
    import sys
    raise SystemExit(main())
