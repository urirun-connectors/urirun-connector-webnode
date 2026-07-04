# urirun-connector-webnode

**Browser over DevTools** — connector ekosystemu [ifURI / urirun](https://github.com/if-uri/urirun).
Schemat URI: `webnode://`

Drive a running browser through the Chrome DevTools Protocol (CDP) over
`webnode://` URI routes. A "webnode" is a browser exposed on a
`--remote-debugging-port`; the connector turns whole-browser and single-page
control into first-class URIs.

## Opis

Two scopes mirror the two CDP debugging modes:

- **`webnode://browser/...`** — whole-browser mode. Talks to the browser-level
  debugger to manage every tab/target:

  | URI | Co robi |
  | --- | --- |
  | `webnode://browser/session/command/launch` | launch a browser with CDP enabled |
  | `webnode://browser/session/query/status` | session status |
  | `webnode://browser/session/command/stop` | stop the session |
  | `webnode://browser/tabs/query/list` | list tabs/targets |
  | `webnode://browser/tab/command/open` · `tab/command/close` | open / close a tab |

- **`webnode://page/...`** — single-page mode. Drives one page/tab:

  | URI | Co robi |
  | --- | --- |
  | `webnode://page/command/navigate` | navigate to a URL |
  | `webnode://page/command/click` · `command/type` | click / type |
  | `webnode://page/query/dom` · `query/text` | read DOM / text |
  | `webnode://page/query/eval` | evaluate JS |
  | `webnode://page/query/screenshot` | screenshot the page |

## Wymagania

- **python:** urirun
- **system:** a Chromium/Chrome reachable over CDP (`--remote-debugging-port`)

## Instalacja (dev)

```bash
pip install -e .
PYTHONPATH=. pytest -q
```

## Powiązane

- [urirun](https://github.com/if-uri/urirun) — rdzeń ekosystemu
- [urirun-connector-browser-control](https://github.com/if-uri/urirun-connector-browser-control) — `browser://` automation
- [urirun-connector-kvm](https://github.com/if-uri/urirun-connector-kvm) — desktop/CDP control on a node
