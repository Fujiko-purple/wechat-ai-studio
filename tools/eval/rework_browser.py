"""R8 isolated synthetic headless-browser preflight + explicit scenarios (Studio rework).

Implemented modes are isolated preflight, six explicit --scenario operations and
the explicit --all aggregate of those same six scenarios across both viewports.
No arguments means an explicit mode was not selected: the default mode says so,
exits non-zero and must never be reported as passed. Single scenarios and
preflight are never overall acceptance; only a complete green --all report is.

Default behaviour (opt-in tool; never imported by the product):
  * creates a throw-away empty root via tempfile.mkdtemp(prefix="rework-browser-")
    and seeds synthetic world/index/worklog inside it;
  * binds a random loopback port (127.0.0.1:0), builds an explicit built-in test
    Config without reading config.local.yaml, env credentials or real data paths;
  * launches a brand-new headless Chromium with a fresh Playwright profile inside
    the temp root (never connects to a user browser, CDP endpoint or service);
  * blocks every request that is not HTTP(S)/WebSocket to 127.0.0.1 on exactly
    that temporary port (Playwright route/WebSocket guard + Chromium resolver);
    the HTTP preflight client refuses redirects instead of following them;
  * --preflight: real loopback HTTP preflight plus a read-only page smoke on
    /records, /reorganize, /views and /inbox at 1280x900 and 375x812, each
    viewport in its own fresh browser context, asserting zero external requests,
    no page/console errors, no horizontal overflow and unchanged synthetic DBs;
  * closes browser, server and temporary root, and exits non-zero on any failure.

The tool is written only for synthetic fixtures. It must not be pointed at a real
profile, data directory, existing service, public site or v3 database.

Useful commands:
  python -X utf8 -B tools/eval/rework_browser_fixture.py
      fixture-only self-check, no browser/server
  python -X utf8 -B tools/eval/rework_browser.py --preflight
      isolated loopback + two-viewport headless read-only smoke (real Chromium)
  python -X utf8 -B tools/eval/rework_browser.py --preflight-only
      synthetic server + HTTP preflight only, still no browser launched
  python -X utf8 -B tools/eval/rework_browser.py --scenario records
      for each viewport a fresh independent seed + temporary loopback server +
      headless Playwright profile; really operates /records (keyboard focus
      entry, select by visible name, template upgrade preview + submit, 409
      conflict keeps inputs, group-switch isolation), checks actual local POSTs
      and the temporary world DB (pending proposals vs. unchanged official
      records), then cleans up per viewport. One scenario only; never full
      acceptance.
  python -X utf8 -B tools/eval/rework_browser.py --scenario reorg-merge
      same per-viewport fresh seed/server/browser isolation, really operating
      the /reorganize ordinary merge workspace by visible names (two synthetic
      entities, field destinations, same-topic trial, preview, save, submit,
      A->B->A scope switch invalidating questions/trial, keyboard focus and no
      horizontal overflow); asserts real POSTs, pending proposal/changeset and
      unchanged official objects. One scenario only; never full acceptance.
  python -X utf8 -B tools/eval/rework_browser.py --scenario reorg-split
      same per-viewport fresh seed/server/browser isolation, really operating
      /reorganize ordinary split on a seeded entity with本群 original messages
      and visible relations: select source by name, edit two parts and assign
      sources/links, preview/save/submit, click human approval in the temporary
      /inbox detail, read back sync status, verify with read-only run_recall
      that new parts are retrievable and the original is no longer active,
      request compensation from the card, approve it in /inbox and verify
      restoration/recall again. One scenario only; never full acceptance.
  python -X utf8 -B tools/eval/rework_browser.py --scenario classification
      same per-viewport fresh baseline seed/server/browser isolation; really
      operates /records ordinary template builder (template by name, edit
      fields/add a field, version preview + publish proposal) and ordinary
      classification merge controls (target/source by name, labeled definition
      controls, directly included/excluded objects by type and name, preview
      and submit), asserting only corresponding pending proposals appear while
      official objects and classification/template versions stay unchanged;
      keyboard focus, A->B->A scope reset and no horizontal overflow at both
      sizes. One scenario only; never full acceptance.
  python -X utf8 -B tools/eval/rework_browser.py --scenario model-settings
      same isolated dual-viewport setup with a synthetic keyless local provider
      stub that must receive zero requests; opens /assistant#models/reply, edits
      primary/backup streaming and per-dimension timeouts by ordinary controls,
      saves and reloads drafts, views declared capabilities then cancels without
      probe egress, checks focus/narrow layout and per-account draft isolation.
      One scenario only; never full acceptance.
  python -X utf8 -B tools/eval/rework_browser.py --scenario memory-review
      same isolated dual-viewport setup, reviewing a pending synthetic memory
      draft, explicit per-item submit and simulated human approval in /inbox.
      One scenario only; never full acceptance.
  python -X utf8 -B tools/eval/rework_browser.py --all
      explicit combined suite: runs the same six scenarios, each in both
      viewports, with an independently seeded temporary world/index/worklog,
      server and fresh headless profile per viewport, then cleans each one up.
      acceptance=true and exit 0 require all six scenarios and both viewports
      complete, every viewport really reporting passed checks, zero external
      network attempts and cleanup ok for every viewport. Only the compact
      aggregate summary is printed; use --report PATH for full details.
  python -X utf8 -B tools/eval/rework_browser.py
      no explicit mode selected: reports status "selection_required", lists the
      available explicit modes/scenarios, acceptance false and exits non-zero (3)
  ... --report C:/some/result.json --evidence-dir C:/some/screenshots

Exit codes: 0 = the requested preflight/single scenario passed every check and
cleanup, or --all met the complete aggregate acceptance gate; 1 = failure
(including a rejected --all gate, external network attempts or cleanup failure);
3 = no explicit mode selected. Neither preflight nor a single scenario ever
claims full acceptance.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
EVAL_DIR = Path(__file__).resolve().parent
for _path in (str(SRC), str(EVAL_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

try:  # script execution (the normal path)
    from rework_browser_fixture import (
        ACCOUNT_A_NAME,
        ACCOUNT_B_NAME,
        CLASS_A1_NAME,
        CLASS_A2_NAME,
        CLASS_B1_NAME,
        CLASS_NEW_NAME,
        GROUP_A_NAME,
        GROUP_B_NAME,
        GROUP_C_NAME,
        PENDING_TEMPLATE_NAME,
        RECORD_A1_TITLE,
        RECORD_A2_TITLE,
        RECORD_B1_TITLE,
        RECORD_NEW_TITLE,
        RECORD_UPDATED_TITLE,
        REORG_DRAFT_TITLES,
        advance_reorg_draft,
        cleanup_fixture,
        force_record_update,
        public_summary,
        seed_fixture,
        seed_memory_fixture,
        seed_models_fixture,
        seed_records_fixture,
        seed_split_fixture,
    )
except ImportError:  # imported as tools.eval.rework_browser
    from .rework_browser_fixture import (  # type: ignore
        ACCOUNT_A_NAME,
        ACCOUNT_B_NAME,
        CLASS_A1_NAME,
        CLASS_A2_NAME,
        CLASS_B1_NAME,
        CLASS_NEW_NAME,
        GROUP_A_NAME,
        GROUP_B_NAME,
        GROUP_C_NAME,
        PENDING_TEMPLATE_NAME,
        RECORD_A1_TITLE,
        RECORD_A2_TITLE,
        RECORD_B1_TITLE,
        RECORD_NEW_TITLE,
        RECORD_UPDATED_TITLE,
        REORG_DRAFT_TITLES,
        advance_reorg_draft,
        cleanup_fixture,
        force_record_update,
        public_summary,
        seed_fixture,
        seed_memory_fixture,
        seed_models_fixture,
        seed_records_fixture,
        seed_split_fixture,
    )

try:  # optional until the records scenario module is present
    import rework_browser_records as records_scenario
except ImportError:  # pragma: no cover - import path for package style
    try:
        from . import rework_browser_records as records_scenario  # type: ignore
    except ImportError:
        records_scenario = None  # type: ignore[assignment]

try:  # optional until the merge scenario module is present
    import rework_browser_merge as merge_scenario
except ImportError:  # pragma: no cover - import path for package style
    try:
        from . import rework_browser_merge as merge_scenario  # type: ignore
    except ImportError:
        merge_scenario = None  # type: ignore[assignment]

try:  # optional until the split scenario module is present
    import rework_browser_split as split_scenario
except ImportError:  # pragma: no cover - import path for package style
    try:
        from . import rework_browser_split as split_scenario  # type: ignore
    except ImportError:
        split_scenario = None  # type: ignore[assignment]

try:  # optional until the classification scenario module is present
    import rework_browser_classification as classification_scenario
except ImportError:  # pragma: no cover - import path for package style
    try:
        from . import rework_browser_classification as classification_scenario  # type: ignore
    except ImportError:
        classification_scenario = None  # type: ignore[assignment]

try:  # optional until the model-settings scenario module is present
    import rework_browser_models as models_scenario
except ImportError:  # pragma: no cover - import path for package style
    try:
        from . import rework_browser_models as models_scenario  # type: ignore
    except ImportError:
        models_scenario = None  # type: ignore[assignment]

try:  # optional until the memory-review scenario module is present
    import rework_browser_memory as memory_scenario
except ImportError:  # pragma: no cover - import path for package style
    try:
        from . import rework_browser_memory as memory_scenario  # type: ignore
    except ImportError:
        memory_scenario = None  # type: ignore[assignment]

DESKTOP = (1280, 900)
MOBILE = (375, 812)
VIEWPORTS = {"desktop-1280x900": DESKTOP, "mobile-375x812": MOBILE}
SMOKE_PAGES: tuple[str, ...] = ("/records", "/reorganize", "/views", "/inbox")
SCENARIO_NAMES: tuple[str, ...] = ("records", "reorg-merge", "reorg-split", "classification",
                                   "model-settings", "memory-review")
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_SELECTION_REQUIRED = 3
EXIT_NO_SCENARIOS = EXIT_SELECTION_REQUIRED  # legacy constant name; report status is selection_required

# Explicit built-in synthetic config. No config.local.yaml, environment
# placeholders, real providers, real search or real data paths are read.
def synthetic_raw_config(root: Path, port: int, index_path: Path) -> dict[str, Any]:
    return {
        "app": {"name": "rework-browser-fixture", "environment": "test", "timezone": "Asia/Shanghai", "config_version": 1},
        "paths": {
            "world_db": str(root / "world.db"),
            "index_db": str(index_path),
            "backup_dir": str(root / "backups"),
            "model_dir": str(root / "models"),
        },
        "admin": {
            "show_examples": False,
            "host": "127.0.0.1",
            "port": int(port),
            "access_token": "",
            "allowed_origins": ["http://127.0.0.1:" + str(port)],
        },
        "bot": {
            "host": "127.0.0.1", "port": 1, "shadow_mode": True, "send_enabled": False,
            "reply_names": [], "require_mention": True, "persona_path": "",
        },
        "storage": {"busy_timeout_ms": 5000, "world_synchronous": "FULL", "index_synchronous": "NORMAL",
                    "backup_interval_hours": 24, "backup_keep_count": 7},
        "index": {"batch_size": 100, "tokenizer_version": "cjk2gram-v1", "chunker_version": "contextual-v1",
                  "target_chunk_chars": 450, "max_embedding_tokens": 480,
                  "message_index_policy": "all_non_noise", "lag_warn_events": 1000,
                  "dead_letter_max_attempts": 5},
        "router": {"recent_message_count": 24, "catalog_max_chars": 800, "speaker_card_max_chars": 150},
        "web_search": {"enabled": False, "approved_queries": {}, "timeout_ms": 4000, "max_calls": 2},
        "context": {"recent_message_count": 100, "max_images_per_turn": 3},
        "curator": {"max_steps": 12, "max_total_tokens": 100000, "timeout_seconds": 120, "allow_auto_approve": False},
        "jobs": {"lease_seconds": 60, "heartbeat_seconds": 15, "max_attempts": 3},
        "llm": {"providers": [], "failover_order": []},
    }


class FixtureError(RuntimeError):
    pass


class CheckFailure(AssertionError):
    def __init__(self, check_id: str, message: str, evidence: Any = None):
        super().__init__(check_id + ": " + message)
        self.check_id = check_id
        self.message = message
        self.evidence = evidence


class WaitTimeout(AssertionError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _short(value: Any, limit: int = 1200) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= limit else value[: limit - 1] + "…"
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        text = repr(value)
    if len(text) > limit:
        return text[: limit - 1] + "…"
    try:
        return json.loads(text)
    except Exception:
        return text


def _json_body(value: str | None) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except Exception:
        return None


def _is_visible_outline(info: dict[str, Any] | None) -> bool:
    if not info:
        return False
    width = str(info.get("outlineWidth") or "0").replace("px", "")
    try:
        wide = float(width) > 0
    except ValueError:
        wide = False
    return ((str(info.get("outlineStyle") or "none") != "none" and wide)
            or str(info.get("boxShadow") or "none") != "none")


def _sqlite_rows(path: str, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]


def _sqlite_one(path: str, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
    rows = _sqlite_rows(path, sql, params)
    return rows[0] if rows else None


def _payload_title(raw: Any) -> str:
    data = _json_body(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict):
        return ""
    for candidate in (
        data.get("title"),
        (data.get("fields") or {}).get("title") if isinstance(data.get("fields"), dict) else None,
        (data.get("after") or {}).get("title") if isinstance(data.get("after"), dict) else None,
        (data.get("payload") or {}).get("title") if isinstance(data.get("payload"), dict) else None,
    ):
        if isinstance(candidate, str):
            return candidate
    return ""


def _payload_definition_name(raw: Any) -> str:
    data = _json_body(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict):
        return ""
    definition = data.get("definition")
    if isinstance(definition, dict) and isinstance(definition.get("name"), str):
        return definition["name"]
    nested = data.get("payload")
    if isinstance(nested, dict):
        return _payload_definition_name(nested)
    return ""


def _split_local(url: str, port: int, schemes: tuple[str, ...]) -> bool:
    try:
        parts = urlsplit(str(url or ""))
        if parts.scheme.lower() not in schemes:
            return False
        if (parts.hostname or "").lower() != "127.0.0.1":
            return False
        actual = parts.port
    except ValueError:
        return False
    return actual is not None and int(actual) == int(port)


def _is_allowed_local_http(url: str, port: int) -> bool:
    """Only HTTP(S) to 127.0.0.1 on exactly the temporary server port."""
    return _split_local(url, port, ("http", "https"))


def _is_allowed_local_websocket(url: str, port: int) -> bool:
    return _split_local(url, port, ("ws", "wss"))


def _classify_request(url: str, port: int) -> str:
    """'allow' same-port loopback HTTP(S); 'pass' inert in-memory schemes; else 'block'."""
    try:
        scheme = urlsplit(str(url or "")).scheme.lower()
    except ValueError:
        return "block"
    if scheme in ("http", "https"):
        return "allow" if _is_allowed_local_http(url, port) else "block"
    if scheme in ("data", "blob", "about"):
        return "pass"
    return "block"


def _classify_websocket(url: str, port: int) -> str:
    return "allow" if _is_allowed_local_websocket(url, port) else "block"


def _get_header(headers: Any, name: str) -> str:
    wanted = name.lower()
    try:
        for key, value in dict(headers).items():
            if str(key).lower() == wanted:
                return str(value)
    except Exception:
        return ""
    return ""


def _db_logical_digest(path: str | Path) -> str:
    """Deterministic read-only logical dump digest; catches any DB mutation."""
    digest = hashlib.sha256()
    target = Path(path).resolve()
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        objects = conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
        for row in objects:
            digest.update(repr(tuple(row)).encode("utf-8"))
            digest.update(b"\n")
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        for (name,) in tables:
            quoted = '"' + str(name).replace('"', '""') + '"'
            digest.update(b"TABLE " + str(name).encode("utf-8") + b"\n")
            try:
                rows = conn.execute("SELECT * FROM " + quoted + " ORDER BY rowid").fetchall()
            except sqlite3.OperationalError:
                rows = sorted(conn.execute("SELECT * FROM " + quoted).fetchall(), key=repr)
            for row in rows:
                digest.update(repr(tuple(row)).encode("utf-8"))
                digest.update(b"\n")
    return digest.hexdigest()


class _RefuseRedirectHandler(urllib.request.HTTPRedirectHandler):
    """The preflight client never follows a redirect (which could change port)."""

    def __init__(self, redirects: list[dict[str, Any]]):
        self._redirects = redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        location = ""
        try:
            location = str(headers.get("Location", "") or "") if headers is not None else ""
        except Exception:
            location = ""
        self._redirects.append({
            "from": str(getattr(req, "full_url", req))[:300],
            "status": int(code),
            "location": location[:500],
            "target": str(newurl)[:500],
        })
        raise urllib.error.HTTPError(
            str(getattr(req, "full_url", "")), int(code), "redirect refused by preflight", headers, fp
        )


def _build_local_opener(base_url: str, redirects: list[dict[str, Any]]) -> urllib.request.OpenerDirector:
    """No environment proxy, no redirect following; only the isolated loopback base."""
    if not base_url.startswith("http://127.0.0.1:"):
        raise FixtureError("preflight opener only accepts the isolated loopback base URL")
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirectHandler(redirects))


def _remove_temp_root(root: Path, attempts: int = 8, delay: float = 0.25) -> dict[str, Any]:
    """Remove only this run's throw-away root; report whether it is really gone."""
    last = ""
    used = 0
    for used in range(1, attempts + 1):
        if not root.exists():
            return {"ok": True, "removed": True, "attempts": used - 1, "errors": []}
        try:
            shutil.rmtree(root)
        except OSError as exc:
            last = type(exc).__name__ + ": " + str(exc)[:240]
            time.sleep(delay)
        else:
            break
    removed = not root.exists()
    return {"ok": removed, "removed": removed, "attempts": used,
            "errors": [] if removed else [last or "temporary root still exists"]}


class IsolatedServer:
    """Random-port loopback uvicorn server; no background controllers are started."""

    def __init__(self, root: Path, fixture: dict[str, Any]):
        from wxbot_studio.admin.app import create_app
        from wxbot_studio.admin.security import AdminSecurityPolicy
        from wxbot_studio.core.config import Config

        self.root = root
        self.fixture = fixture
        self.sock: socket.socket | None = None
        self.port = 0
        self.base_url = ""
        self.cfg = None
        self.policy = None
        self.app = None
        self.health: dict[str, Any] = {}
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None
        self.server = None
        self._stop_report: dict[str, Any] | None = None
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(("127.0.0.1", 0))
            self.port = int(self.sock.getsockname()[1])
            self.sock.listen(128)
            self.sock.setblocking(False)
            self.base_url = "http://127.0.0.1:" + str(self.port)
            raw = synthetic_raw_config(root, self.port, Path(fixture["index_db"]))
            if isinstance(fixture.get("model_llm"), dict):
                raw["llm"] = fixture["model_llm"]
            elif isinstance(fixture.get("memory_llm"), dict):
                raw["llm"] = fixture["memory_llm"]
            self.cfg = Config(raw=raw, sources=(), base_dir=root)
            self.policy = AdminSecurityPolicy.from_config(self.cfg)
            if self.policy.bind_host != "127.0.0.1" or self.policy.port != self.port or self.policy.requires_token:
                raise FixtureError("unexpected synthetic admin security policy")
            self.app = create_app(self.cfg, policy=self.policy)
            if getattr(self.app.state, "router_errors", None):
                raise FixtureError("admin router errors: " + repr(self.app.state.router_errors))
            # nav_ready holds NAV keys, not router module names: /records -> "open_records".
            missing = {"open_records", "reorganize", "views", "inbox"} - set(self.app.state.nav_ready)
            if missing:
                raise FixtureError("required admin pages not ready: " + repr(sorted(missing)))
        except BaseException:
            if self.sock is not None:
                try:
                    self.sock.close()
                except OSError:
                    pass
            raise

    def start(self, timeout: float = 15.0) -> None:
        import uvicorn

        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port, log_level="warning",
            access_log=False, lifespan="off", timeout_graceful_shutdown=2,
        )
        self.server = uvicorn.Server(config)

        def run() -> None:
            try:
                self.server.run(sockets=[self.sock])
            except BaseException as exc:  # surfaced by start()
                self._error = exc

        self._thread = threading.Thread(target=run, name="rework-browser-isolated-server", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._error is not None:
                raise FixtureError("isolated server failed: " + repr(self._error))
            if getattr(self.server, "started", False):
                break
            time.sleep(0.03)
        else:
            raise FixtureError("isolated server did not start on loopback")
        if self._thread is None or not self._thread.is_alive():
            raise FixtureError("isolated server thread exited during startup: " + repr(self._error))
        # No proxy from the environment, no redirect following for this loopback probe.
        opener = _build_local_opener(self.base_url, [])
        with opener.open(self.base_url + "/api/health", timeout=5) as response:
            if int(response.status) != 200:
                raise FixtureError("isolated server health not ready: HTTP " + str(response.status))
            self.health = json.loads(response.read().decode("utf-8"))

    def stop(self) -> dict[str, Any]:
        """Stop uvicorn, join its thread and close the socket; idempotent + verifiable."""
        if self._stop_report is not None:
            return dict(self._stop_report)
        requested = False
        if self.server is not None:
            self.server.should_exit = True
            requested = True
            try:
                self.server.force_exit = True
            except Exception:
                pass
        joined = True
        if self._thread is not None:
            self._thread.join(timeout=8)
            joined = not self._thread.is_alive()
        socket_closed = True
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            try:
                socket_closed = self.sock.fileno() < 0
            except OSError:
                socket_closed = True
        self._stop_report = {
            "ok": bool(joined and socket_closed),
            "server_requested": requested,
            "thread_joined": bool(joined),
            "socket_closed": bool(socket_closed),
        }
        return dict(self._stop_report)


@dataclass
class PageLogs:
    requests: list[dict[str, Any]] = field(default_factory=list)
    responses: list[dict[str, Any]] = field(default_factory=list)
    failed_requests: list[dict[str, Any]] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    console_errors: list[str] = field(default_factory=list)
    dialogs: list[dict[str, Any]] = field(default_factory=list)

    def count_requests(self, path_suffix: str, method: str | None = None) -> int:
        out = 0
        for item in self.requests:
            if str(item.get("path") or "").endswith(path_suffix) and (method is None or item.get("method") == method):
                out += 1
        return out

    def count_responses(self, path_suffix: str, status: int | None = None) -> int:
        out = 0
        for item in self.responses:
            if str(item.get("path") or "").endswith(path_suffix) and (status is None or item.get("status") == status):
                out += 1
        return out

    def statuses_for(self, path_suffix: str) -> list[int]:
        return [int(item.get("status") or 0) for item in self.responses if str(item.get("path") or "").endswith(path_suffix)]


class ScenarioContext:
    def __init__(self, suite: "BrowserAcceptance", name: str, viewport_name: str, page: Any, logs: PageLogs):
        self.suite = suite
        self.name = name
        self.viewport_name = viewport_name
        self.width, self.height = VIEWPORTS[viewport_name]
        self.page = page
        self.logs = logs
        self.checks: list[dict[str, Any]] = []

    # ── assertions ──────────────────────────────────────────────────────────
    def check(self, check_id: str, condition: Any, evidence: Any = "") -> None:
        ok = bool(condition)
        self.checks.append({"id": check_id, "ok": ok, "evidence": _short(evidence, 800)})
        if not ok:
            raise CheckFailure(check_id, "状态与预期不符" if not evidence else str(_short(evidence, 700)), _short(evidence))

    def require(self, check_id: str, message: str, condition: Any, evidence: Any = "") -> None:
        if not condition:
            self.checks.append({"id": check_id, "ok": False, "evidence": _short(evidence or message, 800)})
            raise CheckFailure(check_id, message, _short(evidence if evidence not in (None, "") else message))
        self.checks.append({"id": check_id, "ok": True, "evidence": _short(evidence, 800)})

    # ── navigation/waits ────────────────────────────────────────────────────
    def goto(self, path: str, *, wait_ready: bool = True) -> None:
        self.page.goto(self.suite.server.base_url + path, wait_until="domcontentloaded", timeout=self.suite.timeout_ms)
        if wait_ready:
            self.wait_page_ready(path)

    def wait_until(self, predicate: Callable[[], Any], timeout: float | None = None, what: str = "condition") -> Any:
        limit = (timeout if timeout is not None else self.suite.timeout_ms / 1000.0)
        deadline = time.monotonic() + limit
        last: Any = None
        while time.monotonic() < deadline:
            try:
                got = predicate()
                if got:
                    return got
                last = got
            except Exception as exc:
                last = exc
            try:
                self.page.wait_for_timeout(50)
            except Exception:
                time.sleep(0.05)
        raise WaitTimeout("等待超时：" + what + "；最后观察=" + repr(_short(last, 300)))

    def wait_text(self, selector: str, needle: str, timeout: float | None = None, *, visible: bool = True) -> str:
        loc = self.page.locator(selector).first
        if visible:
            loc.wait_for(state="visible", timeout=self.suite.timeout_ms)
        self.wait_until(lambda: needle in (loc.inner_text(timeout=1000) or ""), timeout=timeout, what=selector + " 包含 " + needle)
        return loc.inner_text()

    def text(self, selector: str) -> str:
        return self.page.locator(selector).first.inner_text()

    def path(self) -> str:
        return urlsplit(self.page.url).path

    def wait_path(self, expected: str, timeout: float | None = None) -> None:
        self.wait_until(lambda: self.path() == expected, timeout=timeout, what="path " + expected)

    def wait_page_ready(self, path: str | None = None) -> None:
        current = urlsplit(path if path is not None else self.page.url).path
        if current == "/records":
            self.wait_until(
                lambda: self.page.evaluate(
                    "() => { const s=document.getElementById('records-scope'); const n=document.getElementById('records-scope-note');"
                    " const l=document.getElementById('record-list'); return !!(s&&!s.disabled&&s.options.length&&n&&!n.textContent.includes('正在加载')"
                    " &&l&&!l.textContent.includes('正在加载记录')); }"
                ),
                what="records page boot",
            )
        elif current == "/reorganize":
            self.wait_until(
                lambda: self.page.evaluate(
                    "() => { const s=document.getElementById('reorg-scope'); const l=document.getElementById('reorg-list');"
                    " return !!(s&&s.options.length&&s.value!==''&&l&&!l.textContent.includes('正在加载')); }"
                ),
                what="reorganize page boot",
            )
        elif current == "/views":
            self.wait_until(
                lambda: self.page.evaluate(
                    "() => { const s=document.getElementById('scope'); const t=document.getElementById('classification-toggle');"
                    " return !!(s&&!s.disabled&&s.options.length&&t&&window.AdminUI); }"
                ),
                what="views page boot",
            )
        elif current == "/inbox":
            self.wait_until(
                lambda: self.page.evaluate(
                    "() => { return !!(document.querySelector('.review-list')||document.querySelector('.review-layout')"
                    " ||document.querySelector('.review-empty')||document.querySelector('.callout-error')); }"
                ),
                what="inbox page loaded",
            )
        elif current.startswith("/inbox/"):
            self.wait_until(
                lambda: self.page.evaluate(
                    "() => { return !!(document.querySelector('.review-layout')||document.querySelector('.callout-error')||document.querySelector('.review-feedback')); }"
                ),
                what="inbox detail loaded",
            )
        else:
            self.page.wait_for_load_state("domcontentloaded", timeout=self.suite.timeout_ms)

    # ── keyboard/focus/layout ────────────────────────────────────────────────
    def active_info(self) -> dict[str, Any] | None:
        return self.page.evaluate(
            "() => { const a=document.activeElement; if(!a)return null; const s=getComputedStyle(a); const r=a.getBoundingClientRect();"
            " return {id:a.id||'',tag:a.tagName,href:a.getAttribute('href'),text:(a.innerText||a.getAttribute('aria-label')||'').trim().slice(0,100),"
            " outlineStyle:s.outlineStyle,outlineWidth:s.outlineWidth,boxShadow:s.boxShadow,"
            " rect:{x:Math.round(r.x),y:Math.round(r.y),w:Math.round(r.width),h:Math.round(r.height)},"
            " inViewport:r.right>0&&r.left<innerWidth&&r.bottom>0&&r.top<innerHeight}; }"
        )

    def blur(self) -> None:
        self.page.evaluate("() => { try { if(document.activeElement && document.activeElement.blur) document.activeElement.blur(); } catch(e){} }")

    def tab_until(self, selector: str, *, max_presses: int = 140) -> dict[str, Any]:
        for _ in range(max_presses):
            self.page.keyboard.press("Tab")
            info = self.active_info()
            if self.page.evaluate("(sel) => { const a=document.activeElement; return !!(a && a.matches && a.matches(sel)); }", selector):
                return info or {}
        raise CheckFailure("keyboard.focus_reached_" + selector, "Tab 未能在 " + str(max_presses) + " 次内到达控件", selector)

    def focus(self, selector: str) -> None:
        self.page.locator(selector).first.focus()

    def overflow(self, label: str) -> dict[str, Any]:
        metrics = self.page.evaluate(OVERFLOW_JS)
        ok = (
            int(metrics.get("documentScrollWidth") or 0) <= int(metrics.get("viewportWidth") or 0) + 1
            and int(metrics.get("bodyScrollWidth") or 0) <= int(metrics.get("viewportWidth") or 0) + 1
        )
        self.check("layout.no_horizontal_overflow." + label, ok, metrics)
        return metrics

    def select_scope_containing(self, selector: str, group_name: str) -> str:
        def find() -> str:
            return self.page.evaluate(
                "(args) => { const s=document.querySelector(args.selector); if(!s)return '';"
                " for(const o of s.options){ if((o.textContent||'').includes(args.name)) return o.value; } return ''; }",
                {"selector": selector, "name": group_name},
            )
        value = self.wait_until(find, what=selector + " 包含群 " + group_name)
        if self.page.locator(selector).input_value() != value:
            self.page.select_option(selector, value=value)
        return value

    def record_pending_files(self, select_sql: str = "SELECT 1") -> list[dict[str, Any]]:
        return _sqlite_rows(self.suite.fixture["world_db"], select_sql)

    def check_clean_console(self) -> None:
        fatal = list(self.logs.page_errors) + list(self.logs.console_errors)
        self.check("runtime.no_uncaught_page_or_console_errors", not fatal, {"page_errors": self.logs.page_errors, "console_errors": self.logs.console_errors})


OVERFLOW_JS = r"""
() => {
  const de = document.documentElement, b = document.body, vw = de.clientWidth;
  const offenders = [];
  for (const el of document.querySelectorAll('body *')) {
    if (el.closest('dialog:not([open])') || el.closest('[hidden]')) continue;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.position === 'fixed') continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 0) continue;
    if (r.right > vw + 1 || r.left < -1) {
      let p = el.parentElement, contained = false;
      while (p && p !== b) {
        const ps = getComputedStyle(p);
        if ((ps.overflowX === 'auto' || ps.overflowX === 'scroll' || ps.overflowX === 'hidden') && p.scrollWidth >= p.clientWidth) {
          contained = true; break;
        }
        p = p.parentElement;
      }
      if (!contained) offenders.push({
        tag: el.tagName.toLowerCase(), id: el.id || '',
        cls: String(el.className && el.className.baseVal !== undefined ? el.className.baseVal : (el.className || '')).slice(0, 70),
        left: Math.round(r.left), right: Math.round(r.right), width: Math.round(r.width),
        text: (el.innerText || el.getAttribute('aria-label') || '').trim().replace(/\s+/g, ' ').slice(0, 70)
      });
    }
  }
  return {viewportWidth: vw, documentScrollWidth: de.scrollWidth, bodyScrollWidth: b.scrollWidth,
          offenders: offenders.slice(0, 14)};
}
"""


class BrowserAcceptance:
    def __init__(self, *, root: Path, fixture: dict[str, Any], server: IsolatedServer, evidence_dir: Path | None,
                 timeout_ms: int, channel: str | None, only: str = ""):
        self.root = root
        self.fixture = fixture
        self.server = server
        self.evidence_dir = evidence_dir
        self.timeout_ms = timeout_ms
        self.channel = channel
        self.only = [x.strip() for x in only.split(",") if x.strip()]
        self.playwright = None
        self.browser = None
        self.context = None
        self._persistent_context_created = False
        self._playwright_started = False
        self._profile_dir: Path | None = None
        self._isolated_contexts: list[Any] = []
        self._isolated_opened = 0
        self._isolated_closed = 0
        self._isolated_errors: list[str] = []
        self.web_socket_guard_installed = False
        self.external_attempts: list[dict[str, Any]] = []
        self.all_request_count = 0
        self.results: list[dict[str, Any]] = []
        self.started = time.monotonic()
        self.profile_was_fresh = False
        self.browser_version = ""
        # The HTTP preflight *result*; the method performing it is http_preflight().
        self.http_preflight_result: dict[str, Any] = {}
        self.smoke_result: dict[str, Any] = {}
        self.close_report: dict[str, Any] = {}

    def _configure_guards(self, ctx: Any) -> bool:
        """Install the HTTP(S) and WebSocket guards on one browser context."""
        ctx.route("**/*", self._guard_request)
        router = getattr(ctx, "route_web_socket", None)
        if callable(router):
            router("**/*", self._guard_websocket)
            return True
        return False

    def open_browser(self) -> None:
        from playwright.sync_api import sync_playwright

        profile_dir = self.root / "profile" / "chromium"
        if profile_dir.exists():
            raise FixtureError("fresh profile directory already exists")
        profile_dir.mkdir(parents=True, exist_ok=False)
        if any(profile_dir.iterdir()):
            raise FixtureError("fresh profile directory was not empty")
        self._profile_dir = profile_dir
        self.profile_was_fresh = True
        try:
            self.playwright = sync_playwright().start()
            self._playwright_started = True
            kwargs: dict[str, Any] = {
                "user_data_dir": str(profile_dir),
                "headless": True,
                "viewport": {"width": DESKTOP[0], "height": DESKTOP[1]},
                "device_scale_factor": 1,
                "locale": "zh-CN",
                "timezone_id": "Asia/Shanghai",
                "color_scheme": "light",
                "reduced_motion": "reduce",
                "accept_downloads": False,
                "service_workers": "block",
                "args": [
                    "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                    "--disable-component-update", "--disable-background-networking",
                    "--disable-sync", "--disable-default-apps", "--disable-domain-reliability",
                    "--disable-client-side-phishing-detection", "--metrics-recording-only",
                    "--disable-features=Translate,MediaRouter,OptimizationHints,AutofillServerCommunication,InterestFeedContentSuggestions,CalculateNativeWinOcclusion",
                    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                    "--no-proxy-server",
                ],
            }
            if self.channel:
                kwargs["channel"] = self.channel
            self.browser = self.playwright.chromium.launch_persistent_context(**kwargs)
            self._persistent_context_created = True
            self.context = self.browser
            self.context.set_default_timeout(self.timeout_ms)
            self.context.set_default_navigation_timeout(self.timeout_ms)
            self.browser_version = self.browser.browser.version if self.browser.browser else "unknown"
            self.web_socket_guard_installed = self._configure_guards(self.context)
        except BaseException:
            self.close_browser()
            raise

    def new_isolated_context(self, viewport: tuple[int, int]) -> tuple[Any, bool]:
        """Fresh per-viewport browser context: no shared cookies, storage or cache."""
        if self.context is None:
            raise FixtureError("browser is not open")
        engine = getattr(self.context, "browser", None)
        if engine is None:
            raise FixtureError("persistent context exposes no browser for isolated contexts")
        ctx = engine.new_context(
            viewport={"width": int(viewport[0]), "height": int(viewport[1])},
            device_scale_factor=1,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            color_scheme="light",
            reduced_motion="reduce",
            accept_downloads=False,
            service_workers="block",
        )
        ctx.set_default_timeout(self.timeout_ms)
        ctx.set_default_navigation_timeout(self.timeout_ms)
        ws_guarded = self._configure_guards(ctx)
        self._isolated_contexts.append(ctx)
        self._isolated_opened += 1
        return ctx, ws_guarded

    def close_isolated_context(self, ctx: Any) -> bool:
        ok = False
        try:
            ctx.close()
            ok = True
        except Exception as exc:
            self._isolated_errors.append("isolated context close: " + type(exc).__name__ + ": " + str(exc)[:160])
        finally:
            while ctx in self._isolated_contexts:
                self._isolated_contexts.remove(ctx)
        if ok:
            self._isolated_closed += 1
        return ok

    def _guard_request(self, route: Any) -> None:
        url = route.request.url
        if _classify_request(url, self.server.port) in ("allow", "pass"):
            route.continue_()
            return
        self.external_attempts.append({
            "kind": "http",
            "url": str(url)[:500],
            "method": getattr(route.request, "method", ""),
            "resource_type": getattr(route.request, "resource_type", ""),
        })
        route.abort("blockedbyclient")

    def _guard_websocket(self, ws: Any) -> None:
        url = str(getattr(ws, "url", "") or "")
        if _classify_websocket(url, self.server.port) == "allow":
            ws.connect_to_server()
            return
        self.external_attempts.append({"kind": "websocket", "url": url[:500]})
        try:
            ws.close(code=1008, reason="blocked non-local websocket")
        except Exception:
            try:
                ws.close()
            except Exception:
                pass

    def close_browser(self) -> dict[str, Any]:
        """Close isolated contexts, the fresh persistent context and Playwright; report."""
        if self.context is None and self.playwright is None and not self._isolated_contexts and self.close_report:
            return dict(self.close_report)
        while self._isolated_contexts:
            ctx = self._isolated_contexts.pop()
            try:
                ctx.close()
                self._isolated_closed += 1
            except Exception as exc:
                self._isolated_errors.append("isolated context close: " + type(exc).__name__ + ": " + str(exc)[:160])
        context_closed = False
        if self.context is not None:
            try:
                self.context.close()
                context_closed = True
            except Exception as exc:
                self._isolated_errors.append("persistent context close: " + type(exc).__name__ + ": " + str(exc)[:160])
            finally:
                self.context = None
                self.browser = None
        playwright_stopped = False
        if self.playwright is not None:
            try:
                self.playwright.stop()
                playwright_stopped = True
            except Exception as exc:
                self._isolated_errors.append("playwright stop: " + type(exc).__name__ + ": " + str(exc)[:160])
            finally:
                self.playwright = None
        errors = list(self._isolated_errors)
        ok = not errors
        if self._persistent_context_created:
            ok = ok and context_closed
        if self._playwright_started:
            ok = ok and playwright_stopped
        ok = ok and self._isolated_closed >= self._isolated_opened
        report = {
            "ok": bool(ok),
            "browser_opened": bool(self._persistent_context_created),
            "context_closed": bool(context_closed),
            "playwright_stopped": bool(playwright_stopped),
            "isolated_contexts_opened": int(self._isolated_opened),
            "isolated_contexts_closed": int(self._isolated_closed),
            "errors": errors,
        }
        self.close_report = report
        return dict(report)

    def _new_page(self, viewport: tuple[int, int], *, context: Any = None) -> tuple[Any, PageLogs]:
        page = (context if context is not None else self.context).new_page()
        page.set_default_timeout(self.timeout_ms)
        page.set_default_navigation_timeout(self.timeout_ms)
        page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
        logs = PageLogs()

        def on_request(req: Any) -> None:
            self.all_request_count += 1
            parts = urlsplit(req.url)
            body = _json_body(getattr(req, "post_data", None))
            logs.requests.append({"method": req.method, "path": parts.path, "url": req.url[:500], "body": body})

        def on_response(res: Any) -> None:
            parts = urlsplit(res.url)
            logs.responses.append({"method": res.request.method, "path": parts.path, "status": int(res.status)})

        def on_failed(req: Any) -> None:
            parts = urlsplit(req.url)
            if parts.hostname == "127.0.0.1":
                logs.failed_requests.append({"path": parts.path, "failure": getattr(req, "failure", None)})

        def on_pageerror(err: Any) -> None:
            logs.page_errors.append(str(err))

        def on_console(msg: Any) -> None:
            if msg.type == "error":
                text = msg.text
                # An intentional 409/503 fetch rejection is reported by Chromium as
                # "Failed to load resource"; JS exceptions still arrive separately.
                if not text.startswith("Failed to load resource:"):
                    logs.console_errors.append(text[:600])

        def on_dialog(dialog: Any) -> None:
            logs.dialogs.append({"type": dialog.type, "message": dialog.message[:300]})
            try:
                dialog.accept()
            except Exception:
                pass

        page.on("request", on_request)
        page.on("response", on_response)
        page.on("requestfailed", on_failed)
        page.on("pageerror", on_pageerror)
        page.on("console", on_console)
        page.on("dialog", on_dialog)
        page.add_init_script("try{localStorage.clear();sessionStorage.clear();}catch(e){}")
        return page, logs

    def _save_evidence(self, ctx: ScenarioContext, status: str, error: str = "") -> None:
        if self.evidence_dir is None:
            return
        try:
            self.evidence_dir.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", ctx.name)[:90]
            target = self.evidence_dir / (safe + "-" + ctx.viewport_name + "-" + status + ".png")
            ctx.page.screenshot(path=str(target), full_page=True)
        except Exception:
            pass

    def run_scenario(self, name: str, viewport_name: str, func: Callable[[ScenarioContext], None]) -> dict[str, Any]:
        if self.only and not any(name.startswith(prefix) or prefix in name for prefix in self.only):
            return {"name": name, "viewport": viewport_name, "status": "skipped", "checks": [], "duration_ms": 0}
        viewport = VIEWPORTS[viewport_name]
        page, logs = self._new_page(viewport)
        ctx = ScenarioContext(self, name, viewport_name, page, logs)
        started = time.monotonic()
        failure: dict[str, Any] | None = None
        try:
            func(ctx)
            ctx.check_clean_console()
            status = "passed"
        except CheckFailure as exc:
            status = "failed"
            failure = {"check": exc.check_id, "message": exc.message, "evidence": exc.evidence}
        except Exception as exc:  # timeouts and unexpected script errors are failures too
            status = "failed"
            failure = {"check": "unexpected_error", "message": type(exc).__name__ + ": " + str(exc),
                       "traceback": traceback.format_exc(limit=5)}
        duration = int((time.monotonic() - started) * 1000)
        if status == "failed":
            try:
                failure = dict(failure or {})
                failure["url"] = page.url
                failure["page_excerpt"] = (page.locator("body").inner_text(timeout=1000) or "")[:1600]
            except Exception:
                pass
        self._save_evidence(ctx, status, failure.get("message", "") if failure else "")
        result = {
            "name": name, "viewport": viewport_name, "status": status,
            "duration_ms": duration, "checks": ctx.checks,
            "failure": failure,
            "dialogs": logs.dialogs,
            "request_counts": {path: logs.count_requests(path, "POST") for path in sorted({r["path"] for r in logs.requests if r["method"] == "POST"})},
            "page_errors": logs.page_errors, "console_errors": logs.console_errors,
        }
        try:
            page.close()
        except Exception:
            pass
        self.results.append(result)
        return result

    def http_preflight(self) -> dict[str, Any]:
        redirects: list[dict[str, Any]] = []
        opener = _build_local_opener(self.server.base_url, redirects)
        checks: dict[str, Any] = {"redirects": redirects}

        def fetch(path: str) -> tuple[int, str, dict[str, str]]:
            try:
                with opener.open(self.server.base_url + path, timeout=8) as res:
                    return int(res.status), res.read().decode("utf-8", "replace"), dict(res.headers)
            except urllib.error.HTTPError as exc:
                try:
                    body = exc.read().decode("utf-8", "replace")
                except Exception:
                    body = ""
                return int(exc.code), body, dict(exc.headers or {})

        status, body, _headers = fetch("/api/health")
        try:
            health = json.loads(body) if status == 200 and body else {}
        except ValueError:
            health = {}
        if not isinstance(health, dict):
            health = {}
        checks["health"] = {"status": status, "payload": health}
        for path, markers in (
            ("/records", ["records.js", "records-scope", "新建记录提案"]),
            ("/reorganize", ["reorg.js", "reorg-scope", "送交审核"]),
            ("/views", ["classifications.js", "classification-workspace", "分类发布"]),
            ("/inbox", ["inbox.js", "review-list", PENDING_TEMPLATE_NAME]),
        ):
            st, html, hdr = fetch(path)
            csp = _get_header(hdr, "content-security-policy")
            checks[path] = {
                "status": st,
                "markers": {m: (m in html) for m in markers},
                "csp": csp[:80],
                "csp_self_only": ("default-src 'self'" in csp and "connect-src 'self'" in csp),
            }
        security = health.get("security") if isinstance(health.get("security"), dict) else {}
        datastores = health.get("datastores") if isinstance(health.get("datastores"), dict) else {}
        checks["security"] = {
            "bind_host": security.get("bind_host"),
            "port": security.get("port"),
            "opens_on_all_interfaces": security.get("opens_on_all_interfaces"),
            "requires_token": security.get("requires_token"),
        }
        checks["config_sources"] = [str(p) for p in self.server.cfg.sources]
        pages_ok = all(
            item["status"] == 200 and all(item["markers"].values()) and item["csp_self_only"]
            for key, item in checks.items()
            if key.startswith("/")
        )
        checks["ok"] = bool(
            status == 200
            and health.get("status") == "ok"
            and datastores.get("world") is True
            and datastores.get("index") is True
            and pages_ok
            and checks["security"] == {
                "bind_host": "127.0.0.1",
                "port": int(self.server.port),
                "opens_on_all_interfaces": False,
                "requires_token": False,
            }
            and checks["config_sources"] == []
            and not redirects
        )
        self.http_preflight_result = checks
        return checks

    def run_read_only_smoke(self) -> dict[str, Any]:
        """Two isolated viewports x read-only navigation of the four workspace pages.

        No clicks, typing or writes: only navigation plus the page's own boot
        queries. Any external HTTP/WebSocket attempt, non-loopback URL, redirect,
        page/console error, failed request, non-2xx response, horizontal overflow
        or synthetic DB mutation fails the smoke.
        """
        if self.context is None:
            raise FixtureError("browser is not open for the read-only smoke")
        started = time.monotonic()
        checks: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        viewports_out: dict[str, Any] = {}

        def record(check_id: str, ok: Any, evidence: Any = "") -> bool:
            good = bool(ok)
            checks.append({"id": check_id, "ok": good, "evidence": _short(evidence, 600)})
            if not good:
                failures.append({"check": check_id, "evidence": _short(evidence, 500)})
            return good

        db_keys = (("world", "world_db"), ("index", "index_db"), ("worklog", "worklog_db"))
        db_before = {name: _db_logical_digest(self.fixture[key]) for name, key in db_keys}
        for vp_name, (width, height) in VIEWPORTS.items():
            vp_checks: list[dict[str, Any]] = []
            vp_failures: list[dict[str, Any]] = []
            pages_out: dict[str, Any] = {}
            vp_started = time.monotonic()
            ctx: Any = None
            ws_guarded = False
            ctx_closed = False
            try:
                ctx, ws_guarded = self.new_isolated_context((width, height))
            except Exception as exc:
                detail = _short(type(exc).__name__ + ": " + str(exc), 400)
                vp_checks.append({"id": "preflight." + vp_name + ".isolated_context", "ok": False, "evidence": detail})
                vp_failures.append({"check": "preflight." + vp_name + ".isolated_context", "evidence": detail})
            if ctx is not None:
                for path in SMOKE_PAGES:
                    slug = path.strip("/") or "root"
                    prefix = "preflight." + vp_name + "." + slug
                    page_started = time.monotonic()
                    page: Any = None
                    logs = PageLogs()
                    scene: ScenarioContext | None = None
                    status = 0
                    final_url = ""
                    title = ""
                    page_failures: list[dict[str, Any]] = []
                    try:
                        page, logs = self._new_page((width, height), context=ctx)
                        scene = ScenarioContext(self, "preflight-" + slug, vp_name, page, logs)
                        url = self.server.base_url + path
                        response = page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                        status = int(response.status) if response is not None else 0
                        final_url = str(page.url)
                        scene.check(prefix + ".http_200", status == 200, {"status": status})
                        scene.check(prefix + ".no_redirect", final_url == url, {"final_url": final_url, "expected": url})
                        ready_error = ""
                        try:
                            scene.wait_page_ready(path)
                        except Exception as exc:
                            ready_error = type(exc).__name__ + ": " + str(exc)[:300]
                        scene.check(prefix + ".dom_ready", not ready_error, ready_error or "ready")
                        title = page.title() or ""
                        body_text = page.locator("body").inner_text(timeout=2000) or ""
                        metrics = page.evaluate(OVERFLOW_JS) or {}
                        scene.check(prefix + ".title", "Studio" in title, {"title": title[:120]})
                        scene.check(prefix + ".body_non_empty", len(body_text.strip()) > 0, {"chars": len(body_text.strip())})
                        vw = int(metrics.get("viewportWidth") or 0)
                        dw = int(metrics.get("documentScrollWidth") or 0)
                        bw = int(metrics.get("bodyScrollWidth") or 0)
                        scene.check(prefix + ".viewport_width", vw == width, {"viewportWidth": vw, "expected": width})
                        scene.check(prefix + ".no_horizontal_overflow", dw <= vw + 1 and bw <= vw + 1,
                                    {"viewportWidth": vw, "documentScrollWidth": dw, "bodyScrollWidth": bw})
                        scene.check(prefix + ".no_page_errors", not logs.page_errors, logs.page_errors[:3])
                        scene.check(prefix + ".no_console_errors", not logs.console_errors, logs.console_errors[:3])
                        scene.check(prefix + ".no_failed_requests", not logs.failed_requests, logs.failed_requests[:3])
                        bad_urls = [str(r.get("url") or "") for r in logs.requests
                                    if not _is_allowed_local_http(str(r.get("url") or ""), self.server.port)]
                        scene.check(prefix + ".requests_only_loopback_port", not bad_urls, bad_urls[:3])
                        bad_status = [{"path": r.get("path"), "status": r.get("status")} for r in logs.responses
                                      if not 200 <= int(r.get("status") or 0) < 300]
                        scene.check(prefix + ".responses_2xx", not bad_status, bad_status[:4])
                        doc_methods = [str(r.get("method") or "").upper() for r in logs.requests
                                       if str(r.get("url") or "") == url]
                        scene.check(prefix + ".read_only_navigation_get",
                                    bool(doc_methods) and all(m in ("GET", "HEAD") for m in doc_methods),
                                    {"document_methods": doc_methods})
                    except CheckFailure as exc:
                        page_failures.append({"check": exc.check_id, "evidence": _short(exc.evidence, 400)})
                    except Exception as exc:
                        check_id = prefix + ".unexpected_error"
                        detail = _short(type(exc).__name__ + ": " + str(exc), 400)
                        if scene is not None:
                            scene.checks.append({"id": check_id, "ok": False, "evidence": detail})
                        else:
                            vp_checks.append({"id": check_id, "ok": False, "evidence": detail})
                        page_failures.append({"check": check_id, "evidence": detail})
                    if scene is not None:
                        vp_checks.extend(scene.checks)
                        vp_failures.extend(page_failures)
                        if page_failures and self.evidence_dir is not None and page is not None:
                            self._save_evidence(scene, "failed", str(page_failures[0].get("evidence") or "")[:200])
                        pages_out[path] = {
                            "ok": not page_failures and all(c.get("ok") for c in scene.checks),
                            "status": status,
                            "final_url": final_url,
                            "title": title[:120],
                            "requests": len(logs.requests),
                            "responses": len(logs.responses),
                            "post_paths": sorted({str(r.get("path")) for r in logs.requests
                                                  if str(r.get("method") or "").upper() == "POST"}),
                            "checks_total": len(scene.checks),
                            "checks_passed": sum(1 for c in scene.checks if c.get("ok")),
                            "duration_ms": int((time.monotonic() - page_started) * 1000),
                            "failures": page_failures,
                        }
                    else:
                        pages_out[path] = {
                            "ok": False, "status": status, "final_url": final_url, "title": title[:120],
                            "failures": page_failures or [
                                {"check": prefix + ".unexpected_error", "evidence": "page not created"}
                            ],
                        }
                    if page is not None:
                        try:
                            page.close()
                        except Exception as exc:
                            detail = _short(type(exc).__name__ + ": " + str(exc), 300)
                            vp_checks.append({"id": prefix + ".page_closed", "ok": False, "evidence": detail})
                            vp_failures.append({"check": prefix + ".page_closed", "evidence": detail})
                ctx_closed = self.close_isolated_context(ctx)
                ctx_check = "preflight." + vp_name + ".isolated_context_closed"
                vp_checks.append({"id": ctx_check, "ok": bool(ctx_closed), "evidence": {"closed": bool(ctx_closed)}})
                if not ctx_closed:
                    vp_failures.append({"check": ctx_check, "evidence": "isolated context did not close"})
            ws_check = "preflight." + vp_name + ".websocket_guard_installed"
            vp_checks.append({"id": ws_check, "ok": bool(ws_guarded), "evidence": {"web_socket_route": bool(ws_guarded)}})
            if not ws_guarded:
                vp_failures.append({"check": ws_check,
                                    "evidence": "route_web_socket unavailable; non-local WebSocket blocking not proven"})
            viewports_out[vp_name] = {
                "viewport": [width, height],
                "ok": not vp_failures and bool(vp_checks) and all(c.get("ok") for c in vp_checks),
                "isolated_context_created": ctx is not None,
                "isolated_context_closed": bool(ctx_closed),
                "web_socket_guard_installed": bool(ws_guarded),
                "duration_ms": int((time.monotonic() - vp_started) * 1000),
                "pages": pages_out,
                "checks_total": len(vp_checks),
                "checks_passed": sum(1 for c in vp_checks if c.get("ok")),
                "failures": vp_failures,
            }
            checks.extend(vp_checks)
            failures.extend(vp_failures)
        db_after = {name: _db_logical_digest(self.fixture[key]) for name, key in db_keys}
        record("preflight.external_network_attempts_zero", not self.external_attempts, self.external_attempts[:3])
        record("preflight.web_socket_guard_installed", bool(self.web_socket_guard_installed),
               {"persistent_context": bool(self.web_socket_guard_installed)})
        record("preflight.isolated_contexts_closed",
               self._isolated_opened == len(VIEWPORTS) and self._isolated_closed == self._isolated_opened
               and not self._isolated_contexts and not self._isolated_errors,
               {"opened": self._isolated_opened, "closed": self._isolated_closed,
                "active": len(self._isolated_contexts), "errors": self._isolated_errors[:3]})
        record("preflight.db_read_only_unchanged", db_before == db_after,
               {"before": db_before, "after": db_after,
                "different": [k for k in db_before if db_before[k] != db_after.get(k)]})
        record("preflight.both_viewports_ran", set(viewports_out) == set(VIEWPORTS),
               {"viewports": sorted(viewports_out)})
        result = {
            "ok": not failures and all(c.get("ok") for c in checks),
            "read_only": True,
            "pages": list(SMOKE_PAGES),
            "viewports": viewports_out,
            "checks": checks,
            "failures": failures,
            "db_digests_before": db_before,
            "db_digests_after": db_after,
            "db_unchanged": db_before == db_after,
            "external_network_attempts": list(self.external_attempts),
            "total_local_requests_observed": self.all_request_count,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
        self.smoke_result = result
        return result

    def report(self, *, status: str = "finished", started_at: str | None = None, fatal: str = "") -> dict[str, Any]:
        passed = sum(1 for r in self.results if r["status"] == "passed")
        failed = sum(1 for r in self.results if r["status"] == "failed")
        skipped = sum(1 for r in self.results if r["status"] == "skipped")
        checks_total = sum(len(r.get("checks", [])) for r in self.results)
        checks_passed = sum(1 for r in self.results for c in r.get("checks", []) if c.get("ok"))
        failures = [{"scenario": r["name"], "viewport": r["viewport"], **r["failure"]} for r in self.results if r.get("failure")]
        return {
            "tool": "tools/eval/rework_browser.py",
            "purpose": "R8 independent synthetic headless browser preflight (full acceptance scenarios not implemented)",
            "status": status,
            "fatal": fatal,
            "started_at": started_at or _utc_now(),
            "duration_ms": int((time.monotonic() - self.started) * 1000),
            "environment": {
                "temp_root_basename": self.root.name,
                "world_db": "world.db (inside temp root)",
                "index_db": "index.db (inside temp root)",
                "worklog_db": "world.db.govern.db (inside temp root)",
                "loopback_url": self.server.base_url,
                "browser": "Playwright Chromium",
                "browser_version": self.browser_version,
                "headless": True,
                "channel": self.channel or "playwright-bundled-chromium",
                "fresh_user_data_dir": self.profile_was_fresh,
                "config": "built-in synthetic Config; cfg.sources empty; config.local.yaml/env credentials not loaded",
                "external_network": "blocked by Playwright route + route_web_socket + Chromium host resolver; only 127.0.0.1 and the temporary port (redirects refused)",
                "product_processes": "no default service, no background worker/calendar/channel started; only this temporary loopback uvicorn server",
            },
            "fixture": public_summary(self.fixture),
            "http_preflight": self.http_preflight_result,
            "scenarios": self.results,
            "summary": {
                "passed": passed, "failed": failed, "skipped": skipped,
                "checks_total": checks_total, "checks_passed": checks_passed,
                "external_network_attempts": len(self.external_attempts),
                "total_local_requests_observed": self.all_request_count,
            },
            "external_network_attempts": self.external_attempts,
            "failures": failures,
        }


def _persist_report(report_path: str | None, report: dict[str, Any]) -> str:
    if not report_path:
        return ""
    try:
        target = Path(report_path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception as exc:
        return type(exc).__name__ + ": " + str(exc)[:240]
    return ""


def _acceptance_unavailable_report(started_at: str, started: float) -> dict[str, Any]:
    message = (
        "缺少显式选择（未指定执行模式），不能冒充验收通过。请使用 --all（六个已实现场景的隔离组合验收），"
        "或 --scenario records / reorg-merge / reorg-split / classification / model-settings / memory-review（单个场景），"
        "或 --preflight / --preflight-only（隔离预检）。单场景和预检均不代表完整验收通过。"
    )
    return {
        "tool": "tools/eval/rework_browser.py",
        "purpose": "R8 independent synthetic headless browser acceptance: explicit mode selection required",
        "mode": "acceptance",
        "status": "selection_required",
        "acceptance": False,
        "accepted": False,
        "fatal": message,
        "started_at": started_at,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "environment": {
            "temp_root_basename": None,
            "loopback_url": None,
            "browser": "not launched (no explicit mode selected)",
            "config": "not loaded",
            "acceptance": False,
        },
        "fixture": None,
        "http_preflight": None,
        "browser_smoke": None,
        "scenarios": [],
        "available_scenarios": list(SCENARIO_NAMES),
        "available_modes": ["--all", "--scenario NAME", "--preflight", "--preflight-only"],
        "cleanup": None,
        "summary": {
            "passed": 0, "failed": 0, "skipped": 0,
            "acceptance": False, "accepted": False, "exit_code": EXIT_SELECTION_REQUIRED,
            "selection_required": True,
        },
        "failures": [{"check": "acceptance.selection_required", "message": message}],
    }


def _scenario_runtime(name: str) -> tuple[Callable[[Path], dict[str, Any]], Any, str]:
    """Map an explicit scenario name to (independent seed function, module, report label)."""
    if name == "records":
        return seed_records_fixture, records_scenario, "records only"
    if name == "reorg-merge":
        return seed_fixture, merge_scenario, "reorg-merge only"
    if name == "reorg-split":
        return seed_split_fixture, split_scenario, "reorg-split only"
    if name == "classification":
        return seed_fixture, classification_scenario, "classification only"
    if name == "model-settings":
        return seed_models_fixture, models_scenario, "model-settings only"
    if name == "memory-review":
        return seed_memory_fixture, memory_scenario, "memory-review only"
    raise FixtureError("unknown scenario: " + str(name))


def _all_nonneg_int(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)) and value >= 0:
        return int(value)
    return 0


def _all_attempts_info(raw_vp: dict[str, Any]) -> tuple[list[Any], int, bool]:
    """Combine the guard log and scenario-captured attempts, deduplicated for display."""
    requests = raw_vp.get("requests") if isinstance(raw_vp.get("requests"), dict) else {}
    top = raw_vp.get("external_network_attempts")
    evidence_present = isinstance(top, list)
    entries: list[Any] = []
    seen: set[str] = set()
    numeric_count = 0
    for source in (top, requests.get("external_network_attempts")):
        if isinstance(source, list):
            for item in source:
                try:
                    key = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
                except Exception:
                    key = repr(item)
                if key not in seen:
                    seen.add(key)
                    entries.append(item)
        elif isinstance(source, (int, float)) and not isinstance(source, bool):
            numeric_count = max(numeric_count, max(0, int(source)))
        elif source:
            key = "entry:" + repr(source)
            if key not in seen:
                seen.add(key)
                entries.append(source)
    return entries, max(numeric_count, len(entries)), evidence_present


def _all_missing_viewport(scenario_name: str, viewport_name: str, step: str,
                          message: str, status: str = "missing") -> dict[str, Any]:
    return {
        "scenario": scenario_name,
        "viewport": viewport_name,
        "viewport_size": [int(x) for x in VIEWPORTS[viewport_name]],
        "present": False,
        "status": status,
        "checks": [],
        "checks_total": 0,
        "checks_passed": 0,
        "checks_failed": 0,
        "failures": [],
        "failed_steps": [{"step": step, "message": message}],
        "failure_detail": None,
        "fatal": message,
        "http_preflight": None,
        "http_ok": False,
        "network": {
            "ok": False, "external_network_attempts": [], "external_attempts_count": 0,
            "evidence_present": False, "local_http_requests": 0, "http_posts": 0,
        },
        "cleanup": {"ok": False, "missing": True, "reason": message},
        "cleanup_ok": False,
        "calls": {"scenario_runs": 0, "browser_opens": 0, "http_posts": 0, "local_http_requests": 0},
        "requests": {},
        "duration_ms": 0,
    }


def _project_all_viewport(scenario_name: str, viewport_name: str,
                          raw_vp: dict[str, Any]) -> dict[str, Any]:
    """Strictly project one child report viewport; acceptance is never inferred from status alone."""
    checks_field = raw_vp.get("checks")
    checks = checks_field if isinstance(checks_field, list) else []
    checks_total = len(checks)
    checks_passed = sum(1 for item in checks if isinstance(item, dict) and item.get("ok") is True)
    checks_failed = checks_total - checks_passed
    raw_failures_field = raw_vp.get("failures")
    raw_failures = raw_failures_field if isinstance(raw_failures_field, list) else []
    failed_steps: list[dict[str, Any]] = []

    def add_step(step: Any, message: Any = "", evidence: Any = None) -> None:
        key = str(step or "unknown")
        if any(item.get("step") == key for item in failed_steps):
            return
        item: dict[str, Any] = {"step": key, "message": str(message or "")[:800]}
        if evidence is not None:
            item["evidence"] = _short(evidence, 1600)
        failed_steps.append(item)

    for raw_failure in raw_failures:
        if isinstance(raw_failure, dict):
            add_step(raw_failure.get("check") or raw_failure.get("step") or "unknown",
                     raw_failure.get("message") or raw_failure.get("evidence") or "",
                     raw_failure.get("evidence"))
        else:
            add_step("failure", raw_failure)
    fatal = str(raw_vp.get("fatal") or "")
    if fatal:
        add_step("fatal", fatal)

    raw_status = str(raw_vp.get("status") or "")
    http_obj = raw_vp.get("http_preflight")
    http_ok = isinstance(http_obj, dict) and http_obj.get("ok") is True
    cleanup_obj = raw_vp.get("cleanup")
    cleanup_ok = isinstance(cleanup_obj, dict) and cleanup_obj.get("ok") is True
    requests_obj = raw_vp.get("requests") if isinstance(raw_vp.get("requests"), dict) else {}
    post_raw = requests_obj.get("post_count")
    if isinstance(post_raw, (int, float)) and not isinstance(post_raw, bool) and post_raw >= 0:
        http_posts = int(post_raw)
    elif isinstance(requests_obj.get("posts"), list):
        http_posts = len(requests_obj["posts"])
    else:
        http_posts = 0
    local_requests = _all_nonneg_int(requests_obj.get("total_requests"))
    reported_calls = raw_vp.get("calls") if isinstance(raw_vp.get("calls"), dict) else {}
    inferred_runs = 1 if raw_status in ("passed", "failed") else 0
    scenario_runs = (_all_nonneg_int(reported_calls.get("scenario_runs"))
                     if "scenario_runs" in reported_calls else inferred_runs)
    browser_opens = (_all_nonneg_int(reported_calls.get("browser_opens"))
                     if "browser_opens" in reported_calls else inferred_runs)
    external_attempts, external_count, external_evidence = _all_attempts_info(raw_vp)
    network_ok = bool(external_evidence and external_count == 0)
    checks_ok = bool(checks_total > 0 and checks_failed == 0)
    viewport_passed = bool(
        raw_status == "passed" and not fatal and checks_ok and not raw_failures
        and http_ok and network_ok and cleanup_ok
    )

    if checks_total == 0:
        add_step("checks.zero", "scenario viewport reported zero checks")
    elif checks_failed and not raw_failures:
        add_step("checks.failed", str(checks_failed) + " of " + str(checks_total) + " checks failed")
    if raw_status != "passed" and not raw_failures and not fatal:
        add_step("viewport.status_not_passed", "scenario viewport status was " + (raw_status or "missing"))
    if not http_ok:
        add_step("http_preflight.not_ok", "isolated HTTP preflight did not pass")
    if not external_evidence:
        add_step("network.evidence_missing", "external_network_attempts list evidence missing")
    if external_count:
        add_step("network.external_network_attempts_nonzero",
                 str(external_count) + " external network attempt(s) observed", external_attempts[:3])
    if not cleanup_ok and not any(item.get("step", "").startswith("cleanup.") for item in failed_steps):
        add_step("cleanup.not_ok", "resource cleanup did not pass",
                 cleanup_obj if isinstance(cleanup_obj, dict) else None)

    network = {
        "ok": bool(network_ok),
        "external_network_attempts": external_attempts,
        "external_attempts_count": int(external_count),
        "evidence_present": bool(external_evidence),
        "local_http_requests": local_requests,
        "http_posts": http_posts,
    }
    calls = {
        "scenario_runs": scenario_runs,
        "browser_opens": browser_opens,
        "http_posts": http_posts,
        "local_http_requests": local_requests,
    }
    return {
        "scenario": scenario_name,
        "viewport": viewport_name,
        "viewport_size": [int(x) for x in VIEWPORTS[viewport_name]],
        "present": True,
        "status": "passed" if viewport_passed else "failed",
        "checks": checks,
        "checks_total": checks_total,
        "checks_passed": checks_passed,
        "checks_failed": checks_failed,
        "failures": raw_failures,
        "failed_steps": failed_steps,
        "failure_detail": raw_vp.get("failure_detail"),
        "fatal": fatal,
        "http_preflight": http_obj if isinstance(http_obj, dict) else None,
        "http_ok": bool(http_ok),
        "network": network,
        "cleanup": cleanup_obj if isinstance(cleanup_obj, dict) else {"ok": False, "missing": True},
        "cleanup_ok": bool(cleanup_ok),
        "calls": calls,
        "requests": requests_obj,
        "duration_ms": _all_nonneg_int(raw_vp.get("duration_ms")),
    }


def _aggregate_all_scenario_reports(reports: dict[str, Any] | Any) -> dict[str, Any]:
    """Aggregate six isolated child reports; only the complete green gate accepts."""
    source = reports if isinstance(reports, dict) else {}
    expected = list(SCENARIO_NAMES)
    viewport_names = list(VIEWPORTS)
    unexpected = sorted(str(name) for name in source if name not in SCENARIO_NAMES)
    scenarios_out: dict[str, Any] = {}
    summary_scenarios: dict[str, Any] = {}
    top_failures: list[dict[str, Any]] = []

    for name in expected:
        present = name in source and source.get(name) is not None
        child = source.get(name) if present else None
        child_valid = bool(isinstance(child, dict) and child.get("mode") == "scenario"
                           and child.get("scenario") == name)
        raw_viewports = child.get("viewports") if child_valid and isinstance(child.get("viewports"), dict) else {}
        vps: dict[str, Any] = {}
        for vp_name in viewport_names:
            raw_vp = raw_viewports.get(vp_name)
            if not present:
                detail = _all_missing_viewport(name, vp_name, "scenario.missing",
                                               "expected scenario result is missing: " + name)
            elif not child_valid:
                detail = _all_missing_viewport(name, vp_name, "scenario.invalid_report",
                                               "scenario result is not a matching scenario report", "failed")
            elif not isinstance(raw_vp, dict):
                detail = _all_missing_viewport(name, vp_name, "scenario.viewport_missing",
                                               "expected scenario viewport result is missing: " + vp_name)
            else:
                detail = _project_all_viewport(name, vp_name, raw_vp)
            vps[vp_name] = detail
            for step in detail["failed_steps"]:
                row = {"scenario": name, "viewport": vp_name, "check": step["step"],
                       "message": step.get("message", "")}
                if "evidence" in step:
                    row["evidence"] = step["evidence"]
                top_failures.append(row)

        vp_total = len(viewport_names)
        vp_passed = sum(1 for item in vps.values() if item["status"] == "passed")
        checks_total = sum(item["checks_total"] for item in vps.values())
        checks_passed = sum(item["checks_passed"] for item in vps.values())
        checks_failed = sum(item["checks_failed"] for item in vps.values())
        external_count = sum(item["network"]["external_attempts_count"] for item in vps.values())
        call_keys = ("scenario_runs", "browser_opens", "http_posts", "local_http_requests")
        calls = {key: sum(_all_nonneg_int(item["calls"].get(key)) for item in vps.values()) for key in call_keys}
        scenario_passed = bool(present and child_valid and vp_passed == vp_total)
        scenario_complete = bool(present and child_valid)
        scenario_status = "passed" if scenario_passed else ("missing" if not present else "failed")
        scenario_summary = {
            "present": bool(present),
            "complete": scenario_complete,
            "status": scenario_status,
            "viewports_total": vp_total,
            "viewports_passed": vp_passed,
            "viewports_failed": vp_total - vp_passed,
            "checks_total": checks_total,
            "checks_passed": checks_passed,
            "checks_failed": checks_failed,
            "http_ok_all": bool(all(item["http_ok"] for item in vps.values())),
            "network_ok_all": bool(all(item["network"]["ok"] for item in vps.values())),
            "external_network_attempts": external_count,
            "cleanup_ok_all": bool(all(item["cleanup_ok"] for item in vps.values())),
            "calls": calls,
        }
        scenarios_out[name] = {
            "scenario": name,
            "present": bool(present),
            "complete": scenario_complete,
            "status": scenario_status,
            "viewports": vps,
            "summary": scenario_summary,
        }
        summary_scenarios[name] = {
            "present": bool(present),
            "status": scenario_status,
            "viewports": {
                vp_name: {
                    "status": detail["status"],
                    "checks_total": detail["checks_total"],
                    "checks_passed": detail["checks_passed"],
                    "checks_failed": detail["checks_failed"],
                    "failed_steps": [{"step": step["step"], "message": step.get("message", "")}
                                     for step in detail["failed_steps"]],
                    "http_ok": detail["http_ok"],
                    "network_ok": detail["network"]["ok"],
                    "external_network_attempts": detail["network"]["external_attempts_count"],
                    "cleanup_ok": detail["cleanup_ok"],
                    "calls": dict(detail["calls"]),
                }
                for vp_name, detail in vps.items()
            },
        }

    for extra in unexpected:
        top_failures.append({"scenario": extra, "viewport": None, "check": "scenario.unexpected",
                             "message": "unexpected extra scenario result: " + extra})

    expected_vp_total = len(expected) * len(viewport_names)
    scenarios_present = sum(1 for item in scenarios_out.values() if item["present"])
    scenarios_passed = sum(1 for item in scenarios_out.values() if item["status"] == "passed")
    scenarios_failed = sum(1 for item in scenarios_out.values() if item["status"] == "failed")
    scenarios_missing = [name for name, item in scenarios_out.items() if not item["present"]]
    viewports_passed = sum(item["summary"]["viewports_passed"] for item in scenarios_out.values())
    checks_total = sum(item["summary"]["checks_total"] for item in scenarios_out.values())
    checks_passed = sum(item["summary"]["checks_passed"] for item in scenarios_out.values())
    external_total = sum(item["summary"]["external_network_attempts"] for item in scenarios_out.values())
    call_keys = ("scenario_runs", "browser_opens", "http_posts", "local_http_requests")
    total_calls = {key: sum(_all_nonneg_int(item["summary"]["calls"].get(key))
                            for item in scenarios_out.values()) for key in call_keys}
    all_details = [detail for item in scenarios_out.values() for detail in item["viewports"].values()]
    http_ok_all = bool(all_details) and all(item["http_ok"] for item in all_details)
    network_ok_all = bool(all_details) and external_total == 0 and all(item["network"]["ok"] for item in all_details)
    cleanup_all = bool(all_details) and all(item["cleanup_ok"] for item in all_details)
    gates = {
        "six_scenarios_complete": bool(all(item.get("complete") for item in scenarios_out.values())),
        "both_viewports_passed": bool(viewports_passed == expected_vp_total
                                       and all(item["status"] == "passed" for item in scenarios_out.values())),
        "checks_nonzero_all": bool(all_details) and all(item["checks_total"] > 0 for item in all_details),
        "zero_external_network": bool(network_ok_all),
        "cleanup_ok": bool(cleanup_all),
        "no_unexpected_scenarios": not unexpected,
    }
    acceptance = bool(all(gates.values()))
    exit_code = EXIT_OK if acceptance else EXIT_FAILED
    summary = {
        "status": "passed" if acceptance else "failed",
        "acceptance": acceptance,
        "accepted": acceptance,
        "exit_code": exit_code,
        "scenarios_expected": len(expected),
        "scenarios_present": scenarios_present,
        "scenarios_passed": scenarios_passed,
        "scenarios_failed": scenarios_failed,
        "scenarios_missing": scenarios_missing,
        "unexpected_scenarios": unexpected,
        "viewports_expected": expected_vp_total,
        "viewports_passed": viewports_passed,
        "viewports_failed": expected_vp_total - viewports_passed,
        "checks_total": checks_total,
        "checks_passed": checks_passed,
        "checks_failed": checks_total - checks_passed,
        "http_ok_all": http_ok_all,
        "network_ok_all": network_ok_all,
        "external_network_attempts": external_total,
        "cleanup_ok": cleanup_all,
        "calls": total_calls,
        "acceptance_gates": dict(gates),
        "scenario_results": summary_scenarios,
    }
    return {
        "tool": "tools/eval/rework_browser.py",
        "purpose": "R8 independent synthetic headless browser acceptance: six explicit scenarios across two viewports",
        "mode": "all",
        "status": "passed" if acceptance else "failed",
        "acceptance": acceptance,
        "accepted": acceptance,
        "fatal": "",
        "expected_scenarios": expected,
        "expected_viewports": viewport_names,
        "scenario_order": expected,
        "unexpected_scenarios": unexpected,
        "scenarios": scenarios_out,
        "acceptance_gates": dict(gates),
        "cleanup": {
            "ok": cleanup_all,
            "viewports": {name: {vp_name: bool(detail["cleanup_ok"])
                                   for vp_name, detail in item["viewports"].items()}
                           for name, item in scenarios_out.items()},
        },
        "summary": summary,
        "failures": top_failures,
        "started_at": "",
        "duration_ms": 0,
    }


def _run_scenario_mode_report(args: argparse.Namespace, started_at: str, started: float) -> tuple[int, dict[str, Any]]:
    """Explicit single scenario: one fresh independent seed/root/server/browser per viewport.

    Return the child exit code and complete report; the CLI wrapper persists/prints it, while
    --all consumes the same per-scenario report without reimplementing any scenario logic.
    """
    scenario_name = str(args.scenario)
    scenario_label = {"records": "records only", "reorg-merge": "reorg-merge only",
                      "reorg-split": "reorg-split only", "classification": "classification only",
                      "model-settings": "model-settings only", "memory-review": "memory-review only"}.get(scenario_name, scenario_name)
    results: dict[str, Any] = {}
    env_cols: dict[str, dict[str, Any]] = {"temp_roots": {}, "loopback_urls": {}, "browser_versions": {},
                                           "fresh_user_data_dir": {}}
    evidence_base = Path(args.evidence_dir).expanduser() if args.evidence_dir else None
    for vp_name, vp_size in VIEWPORTS.items():
        vp_started = time.monotonic()
        root: Path | None = None
        fixture: dict[str, Any] | None = None
        server: IsolatedServer | None = None
        acc: BrowserAcceptance | None = None
        http_checks: dict[str, Any] = {}
        raw_result: dict[str, Any] | None = None
        fatal = ""
        fatal_traceback = ""
        scenario_invocations = 0
        browser_opens = 0
        vp_evidence = (evidence_base / scenario_name / vp_name) if evidence_base is not None else None
        try:
            seed_fn, scenario_module, scenario_label = _scenario_runtime(scenario_name)
            root = Path(tempfile.mkdtemp(prefix="rework-browser-")).resolve()
            if any(root.iterdir()):
                raise FixtureError("temporary root was not empty")
            fixture = seed_fn(root)
            server = IsolatedServer(root, fixture)
            server.start()
            acc = BrowserAcceptance(root=root, fixture=fixture, server=server, evidence_dir=vp_evidence,
                                    timeout_ms=int(args.timeout_ms), channel=args.channel)
            http_checks = acc.http_preflight()
            if not http_checks.get("ok"):
                raise FixtureError("isolated HTTP preflight failed before " + scenario_name + " scenario; redirects="
                                   + repr(http_checks.get("redirects"))[:240])
            acc.open_browser()
            browser_opens += 1
            if scenario_module is None or not hasattr(scenario_module, "run_viewport_scenario"):
                raise FixtureError(scenario_name + " scenario module is unavailable")
            scenario_invocations += 1
            raw_result = scenario_module.run_viewport_scenario(
                acc, viewport_name=vp_name, viewport=(int(vp_size[0]), int(vp_size[1])),
                fixture=fixture, force_record_update=force_record_update, evidence_dir=vp_evidence,
            )
            if not isinstance(raw_result, dict):
                raise FixtureError(scenario_name + " scenario runner returned no result mapping")
        except Exception as exc:
            fatal = type(exc).__name__ + ": " + str(exc)[:500]
            fatal_traceback = traceback.format_exc(limit=8)
        finally:
            browser_cleanup: dict[str, Any] | None = None
            if acc is not None:
                try:
                    browser_cleanup = acc.close_browser()
                except Exception as exc:
                    browser_cleanup = {"ok": False, "errors": [type(exc).__name__ + ": " + str(exc)[:200]]}
            server_cleanup: dict[str, Any] | None = None
            if server is not None:
                try:
                    server_cleanup = server.stop()
                except Exception as exc:
                    server_cleanup = {"ok": False, "thread_joined": False, "socket_closed": False,
                                      "errors": [type(exc).__name__ + ": " + str(exc)[:200]]}
            fixture_cleanup: dict[str, Any] | None = None
            if fixture is not None:
                try:
                    fixture_cleanup = cleanup_fixture(fixture)
                except Exception as exc:
                    fixture_cleanup = {"ok": False, "hits": -1,
                                       "errors": [type(exc).__name__ + ": " + str(exc)[:200]]}
            root_cleanup: dict[str, Any] | None = _remove_temp_root(root) if root is not None else None
            vp_cleanup = {
                "browser": browser_cleanup, "server": server_cleanup, "temp_root": root_cleanup,
                **({"model_service": fixture_cleanup} if fixture_cleanup is not None else {}),
                "ok": bool(
                    root_cleanup is not None and root_cleanup.get("ok")
                    and (server_cleanup is None or server_cleanup.get("ok"))
                    and (browser_cleanup is None or browser_cleanup.get("ok"))
                    and (fixture_cleanup is None or fixture_cleanup.get("ok"))
                ),
            }
            env_cols["temp_roots"][vp_name] = root.name if root is not None else None
            env_cols["loopback_urls"][vp_name] = server.base_url if server is not None else None
            env_cols["browser_versions"][vp_name] = (getattr(acc, "browser_version", "") if acc is not None else "") or ""
            env_cols["fresh_user_data_dir"][vp_name] = bool(getattr(acc, "profile_was_fresh", False)) if acc is not None else False

        checks = list(raw_result.get("checks") or []) if isinstance(raw_result, dict) else []
        failures = list(raw_result.get("failures") or []) if isinstance(raw_result, dict) else []
        if fatal:
            failures.append({"check": "fatal", "message": fatal})
        elif not isinstance(http_checks, dict) or not http_checks.get("ok"):
            failures.append({"check": "http_preflight", "message": "isolated HTTP preflight did not pass"})
        for key in ("browser", "server", "temp_root", "model_service"):
            item = vp_cleanup.get(key)
            if isinstance(item, dict) and not item.get("ok"):
                failures.append({"check": "cleanup." + key, "message": "resource cleanup failed: " + repr(item)[:300]})
        raw_status = ""
        if isinstance(raw_result, dict):
            raw_status = str(raw_result.get("status") or ("passed" if raw_result.get("ok") else "failed"))
        checks_ok = bool(raw_result is not None and checks and all(isinstance(c, dict) and c.get("ok") for c in checks))
        if raw_result is not None and raw_status == "passed" and not checks_ok and not failures:
            failures.append({"check": "records.result", "message": "scenario returned passed without all checks ok"})
        vp_passed = bool((not fatal) and http_checks.get("ok") and raw_result is not None
                         and raw_status == "passed" and checks_ok and not failures and vp_cleanup.get("ok"))
        failure_detail = None
        if isinstance(raw_result, dict) and raw_result.get("failure_detail") is not None:
            failure_detail = raw_result.get("failure_detail")
        elif fatal:
            failure_detail = {"step": "orchestration", "message": fatal, "traceback": fatal_traceback}
        results[vp_name] = {
            "viewport": vp_name,
            "viewport_size": [int(vp_size[0]), int(vp_size[1])],
            "status": "passed" if vp_passed else "failed",
            "fatal": fatal,
            "seed": {
                "temp_root_basename": root.name if root is not None else None,
                "world_db": "world.db (inside temp root)",
                "index_db": "index.db (inside temp root)",
                "worklog_db": "world.db.govern.db (inside temp root)",
                "fixture": public_summary(fixture) if fixture is not None else None,
            },
            "loopback_url": server.base_url if server is not None else None,
            "http_preflight": http_checks or None,
            "checks": checks,
            "failures": failures,
            "failure_detail": failure_detail,
            "requests": raw_result.get("requests") if isinstance(raw_result, dict)
                        and isinstance(raw_result.get("requests"), dict) else {},
            "external_network_attempts": list(acc.external_attempts) if acc is not None else [],
            "cleanup": vp_cleanup,
            "calls": {"scenario_runs": scenario_invocations, "browser_opens": browser_opens},
            "duration_ms": int((time.monotonic() - vp_started) * 1000),
        }

    all_cleanup_ok = bool(results) and all(v["cleanup"].get("ok") is True for v in results.values())
    viewports_passed = sum(1 for v in results.values() if v["status"] == "passed")
    viewports_failed = sum(1 for v in results.values() if v["status"] != "passed")
    checks_total = sum(len(v["checks"]) for v in results.values())
    checks_passed = sum(sum(1 for c in v["checks"] if isinstance(c, dict) and c.get("ok")) for v in results.values())
    overall_passed = len(results) == len(VIEWPORTS) and viewports_passed == len(VIEWPORTS) and all_cleanup_ok
    status = "passed" if overall_passed else "failed"
    exit_code = EXIT_OK if overall_passed else EXIT_FAILED
    top_failures: list[dict[str, Any]] = []
    for vp_name, v in results.items():
        for item in v["failures"]:
            if isinstance(item, dict):
                top_failures.append({"viewport": vp_name, "check": item.get("check"),
                                     "message": item.get("message") or item.get("evidence") or ""})
    first_fatal = next((v["fatal"] for v in results.values() if v["fatal"]), "")
    external_total = sum(len(v.get("external_network_attempts") or []) for v in results.values())
    post_total = sum(int((v.get("requests") or {}).get("post_count") or 0) for v in results.values())
    report: dict[str, Any] = {
        "tool": "tools/eval/rework_browser.py",
        "purpose": "R8 independent synthetic headless browser scenario (" + scenario_label + "; not full acceptance)",
        "mode": "scenario",
        "scenario": scenario_name,
        "status": status,
        "acceptance": False,
        "accepted": False,
        "fatal": first_fatal,
        "started_at": started_at,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "environment": {
            "temp_root_basenames": env_cols["temp_roots"],
            "loopback_urls": env_cols["loopback_urls"],
            "world_db": "world.db (inside each viewport's independent temp root)",
            "index_db": "index.db (inside each viewport's independent temp root)",
            "worklog_db": "world.db.govern.db (inside each viewport's independent temp root)",
            "browser": "Playwright Chromium: fresh persistent profile per viewport + isolated context, headless",
            "browser_versions": env_cols["browser_versions"],
            "headless": True,
            "channel": args.channel or "playwright-bundled-chromium",
            "fresh_user_data_dir": env_cols["fresh_user_data_dir"],
            "config": "built-in synthetic Config; cfg.sources empty; config.local.yaml/env credentials not loaded",
            "external_network": (
                "Playwright route + route_web_socket + Chromium host resolver; HTTP(S)/WS only to 127.0.0.1 on each "
                "viewport's temporary port; HTTP preflight refuses redirects"
            ),
            "product_processes": (
                "no default service and no background workers; per viewport only its temporary loopback uvicorn "
                "server and temporary headless Chromium profile"
            ),
            "acceptance": False,
        },
        "viewports": results,
        "cleanup": {"ok": all_cleanup_ok, "viewports": {vp: bool(v["cleanup"].get("ok")) for vp, v in results.items()}},
        "summary": {
            "viewports_total": len(results),
            "viewports_passed": viewports_passed,
            "viewports_failed": viewports_failed,
            "checks_total": checks_total,
            "checks_passed": checks_passed,
            "http_ok_all": bool(results) and all(isinstance(v.get("http_preflight"), dict)
                                                 and v["http_preflight"].get("ok") is True for v in results.values()),
            "cleanup_ok": all_cleanup_ok,
            "external_network_attempts": external_total,
            "post_requests_observed": post_total,
            "acceptance": False,
            "exit_code": exit_code,
        },
        "failures": top_failures,
    }
    if first_fatal:
        report["fatal_traceback"] = next((v["failure_detail"].get("traceback", "") for v in results.values()
                                          if v["fatal"] and isinstance(v.get("failure_detail"), dict)), "")
    return exit_code, report


def _run_scenario_mode(args: argparse.Namespace, started_at: str, started: float) -> int:
    """Run one explicit scenario and emit its full report; never claims acceptance."""
    exit_code, report = _run_scenario_mode_report(args, started_at, started)
    write_error = _persist_report(args.report, report)
    if write_error:
        report["status"] = "failed"
        report["summary"]["exit_code"] = EXIT_FAILED
        report["failures"].append({"check": "report.write", "message": write_error})
        exit_code = EXIT_FAILED
        print("report write failed: " + write_error, file=sys.stderr)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return exit_code


def _all_console_summary(report: dict[str, Any], report_path: str | None,
                         write_error: str = "") -> dict[str, Any]:
    """Only the compact aggregate summary for stdout; complete details go to --report."""
    requested = str(Path(report_path).expanduser()) if report_path else ""
    console: dict[str, Any] = {
        "tool": report.get("tool", "tools/eval/rework_browser.py"),
        "mode": "all",
        "status": report.get("status", "failed"),
        "acceptance": report.get("acceptance") is True,
        "accepted": report.get("accepted") is True,
        "report_path": requested,
        "report_saved": bool(requested and not write_error),
        "summary": report.get("summary", {}),
    }
    if write_error:
        console["report_write_error"] = write_error
    return console


def _run_all_scenarios_mode(args: argparse.Namespace, started_at: str, started: float) -> int:
    """Explicit six-scenario aggregate: reuse the isolated single-scenario runner for every name.

    Each child run still creates its own seed/root/server/browser and cleans up for each viewport.
    Nothing here changes scenario assertions; acceptance is recomputed strictly from the six
    child reports by _aggregate_all_scenario_reports and only printed as a compact summary.
    """
    reports: dict[str, Any] = {}
    for name in SCENARIO_NAMES:
        child_args = argparse.Namespace(**vars(args))
        child_args.scenario = name
        child_args.all_scenarios = False
        child_args.report = None
        try:
            _child_code, child_report = _run_scenario_mode_report(
                child_args, _utc_now(), time.monotonic())
            reports[name] = child_report
        except Exception as exc:
            # Keep running the remaining explicit scenarios. The invalid child has both
            # expected viewports absent, so the strict aggregate marks it failed.
            reports[name] = {
                "tool": "tools/eval/rework_browser.py",
                "mode": "scenario",
                "scenario": name,
                "status": "failed",
                "acceptance": False,
                "accepted": False,
                "fatal": type(exc).__name__ + ": " + str(exc)[:500],
                "viewports": {},
                "summary": {"exit_code": EXIT_FAILED},
            }
    report = _aggregate_all_scenario_reports(reports)
    report["started_at"] = started_at
    report["duration_ms"] = int((time.monotonic() - started) * 1000)
    if args.report:
        report["report_path"] = str(Path(args.report).expanduser())
    write_error = _persist_report(args.report, report)
    if write_error:
        report["status"] = "failed"
        report["acceptance"] = False
        report["accepted"] = False
        report["summary"]["status"] = "failed"
        report["summary"]["acceptance"] = False
        report["summary"]["accepted"] = False
        report["summary"]["exit_code"] = EXIT_FAILED
        report["failures"].append({"scenario": None, "viewport": None,
                                   "check": "report.write", "message": write_error})
        print("report write failed: " + write_error, file=sys.stderr)
    console = _all_console_summary(report, args.report, write_error)
    print(json.dumps(console, ensure_ascii=False, indent=2))
    return int(report["summary"]["exit_code"])



def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rework_browser.py",
        description=(
            "R8 isolated synthetic Studio preflight: temporary empty root, synthetic world/index/worklog, "
            "random 127.0.0.1:0 loopback server, six explicit isolated --scenario modes and their --all "
            "combined suite, plus (with --preflight) a fresh headless Playwright profile. "
            "Never connects to an existing browser, service, config, credential or real data."
        ),
    )
    mode_flags = parser.add_mutually_exclusive_group()
    mode_flags.add_argument(
        "--all", dest="all_scenarios", action="store_true",
        help="run all six existing explicit scenarios in both viewports via the isolated single-scenario runner; "
             "acceptance=true and exit 0 only for the complete green zero-egress cleanup-ok aggregate",
    )
    mode_flags.add_argument(
        "--preflight", action="store_true",
        help="real isolated loopback + HTTP preflight + two-viewport headless read-only browser smoke",
    )
    mode_flags.add_argument(
        "--preflight-only", action="store_true",
        help="HTTP preflight only against the isolated loopback server; no browser launched",
    )
    parser.add_argument(
        "--scenario", default=None, choices=list(SCENARIO_NAMES),
        help="run one explicit isolated operation scenario against fresh per-viewport seeds "
             "(records, reorg-merge, reorg-split, classification, model-settings, memory-review); "
             "separate from --preflight/--all and never full acceptance",
    )
    parser.add_argument("--report", default=None, help="optional path to write the JSON report")
    parser.add_argument("--evidence-dir", default=None, help="optional directory for failure screenshots")
    parser.add_argument("--timeout-ms", type=int, default=20000, help="navigation/check timeout in ms (default 20000)")
    parser.add_argument("--channel", default=None, help="optional Playwright Chromium channel (default: bundled Chromium)")
    args = parser.parse_args(argv)
    if args.timeout_ms <= 0:
        parser.error("--timeout-ms must be positive")
    if args.scenario and (args.preflight or args.preflight_only or args.all_scenarios):
        parser.error("--scenario cannot be combined with --preflight/--preflight-only/--all")

    started_at = _utc_now()
    started = time.monotonic()
    if not args.preflight and not args.preflight_only and not args.scenario and not args.all_scenarios:
        report = _acceptance_unavailable_report(started_at, started)
        write_error = _persist_report(args.report, report)
        code = EXIT_SELECTION_REQUIRED
        if write_error:
            report["status"] = "failed"
            report["failures"].append({"check": "report.write", "message": write_error})
            report["summary"]["exit_code"] = EXIT_FAILED
            code = EXIT_FAILED
            print("report write failed: " + write_error, file=sys.stderr)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return code

    if args.scenario:
        return _run_scenario_mode(args, started_at, started)
    if args.all_scenarios:
        return _run_all_scenarios_mode(args, started_at, started)

    mode = "preflight" if args.preflight else "preflight_only"
    root: Path | None = None
    fixture: dict[str, Any] | None = None
    server: IsolatedServer | None = None
    acc: BrowserAcceptance | None = None
    http_checks: dict[str, Any] = {}
    smoke: dict[str, Any] | None = None
    fatal = ""
    fatal_traceback = ""
    cleanup: dict[str, Any] = {"browser": None, "server": None, "temp_root": None, "ok": False}
    evidence_dir = Path(args.evidence_dir).expanduser() if args.evidence_dir else None
    try:
        root = Path(tempfile.mkdtemp(prefix="rework-browser-")).resolve()
        if any(root.iterdir()):
            raise FixtureError("temporary root was not empty")
        fixture = seed_fixture(root)
        server = IsolatedServer(root, fixture)
        server.start()
        acc = BrowserAcceptance(
            root=root, fixture=fixture, server=server, evidence_dir=evidence_dir,
            timeout_ms=int(args.timeout_ms), channel=args.channel,
        )
        http_checks = acc.http_preflight()
        if mode == "preflight" and http_checks.get("ok"):
            acc.open_browser()
            smoke = acc.run_read_only_smoke()
    except Exception as exc:
        fatal = type(exc).__name__ + ": " + str(exc)[:500]
        fatal_traceback = traceback.format_exc(limit=6)
    finally:
        browser_cleanup: dict[str, Any] | None = None
        if acc is not None:
            try:
                browser_cleanup = acc.close_browser()
            except Exception as exc:
                browser_cleanup = {"ok": False, "errors": [type(exc).__name__ + ": " + str(exc)[:200]]}
        server_cleanup: dict[str, Any] | None = None
        if server is not None:
            try:
                server_cleanup = server.stop()
            except Exception as exc:
                server_cleanup = {"ok": False, "thread_joined": False, "socket_closed": False,
                                  "errors": [type(exc).__name__ + ": " + str(exc)[:200]]}
        root_cleanup: dict[str, Any] | None = _remove_temp_root(root) if root is not None else None
        cleanup["browser"] = browser_cleanup
        cleanup["server"] = server_cleanup
        cleanup["temp_root"] = root_cleanup
        cleanup["ok"] = bool(
            root_cleanup is not None and root_cleanup.get("ok")
            and (server_cleanup is None or server_cleanup.get("ok"))
            and (browser_cleanup is None or browser_cleanup.get("ok"))
        )

    http_ok = bool(http_checks.get("ok"))
    smoke_ok = bool(smoke.get("ok")) if isinstance(smoke, dict) else False
    cleanup_ok = bool(cleanup.get("ok"))
    if mode == "preflight_only":
        passed = (not fatal) and http_ok and cleanup_ok
    else:
        passed = (not fatal) and http_ok and smoke_ok and cleanup_ok
    status = "passed" if passed else "failed"
    exit_code = EXIT_OK if passed else EXIT_FAILED

    failures: list[dict[str, Any]] = []
    if fatal:
        failures.append({"check": "fatal", "message": fatal})
    if http_checks and not http_ok and not fatal:
        detail = "HTTP preflight checks did not all pass"
        if http_checks.get("redirects"):
            detail += "; redirect refused: " + repr(http_checks["redirects"][:2])[:260]
        failures.append({"check": "http_preflight", "message": detail})
    if mode == "preflight" and isinstance(smoke, dict):
        smoke_failures = smoke.get("failures") or []
        for item in smoke_failures:
            if isinstance(item, dict):
                failures.append(dict(item))
        if not smoke_ok and not smoke_failures:
            failures.append({"check": "browser_smoke", "message": "read-only smoke did not pass"})
    for key in ("browser", "server", "temp_root"):
        item = cleanup.get(key)
        if isinstance(item, dict) and not item.get("ok"):
            failures.append({"check": "cleanup." + key, "message": "resource cleanup failed: " + repr(item)[:300]})

    smoke_checks = smoke.get("checks") if isinstance(smoke, dict) and isinstance(smoke.get("checks"), list) else []
    report: dict[str, Any] = {
        "tool": "tools/eval/rework_browser.py",
        "purpose": "R8 independent synthetic headless browser preflight (read-only; not full acceptance)",
        "mode": mode,
        "status": status,
        "acceptance": False,
        "accepted": False,
        "fatal": fatal,
        "started_at": started_at,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "environment": {
            "temp_root_basename": root.name if root is not None else None,
            "world_db": "world.db (inside temp root)",
            "index_db": "index.db (inside temp root)",
            "worklog_db": "world.db.govern.db (inside temp root)",
            "loopback_url": server.base_url if server is not None else None,
            "browser": (
                "Playwright Chromium: fresh persistent profile + one isolated context per viewport, headless"
                if mode == "preflight" else "not launched (HTTP-only preflight)"
            ),
            "browser_version": (acc.browser_version if acc is not None else "") or "",
            "headless": True,
            "channel": args.channel or "playwright-bundled-chromium",
            "fresh_user_data_dir": bool(acc.profile_was_fresh) if acc is not None else False,
            "config": "built-in synthetic Config; cfg.sources empty; config.local.yaml/env credentials not loaded",
            "external_network": (
                "Playwright route + route_web_socket + Chromium host resolver; HTTP(S)/WS only to 127.0.0.1 on the temporary port; "
                "HTTP preflight refuses redirects"
            ),
            "product_processes": (
                "no default service and no background workers; only the temporary loopback uvicorn server and "
                "(with --preflight) a temporary headless Chromium profile"
            ),
            "acceptance": False,
        },
        "fixture": public_summary(fixture) if fixture is not None else None,
        "http_preflight": http_checks or None,
        "browser_smoke": smoke if mode == "preflight" else None,
        "cleanup": cleanup,
        "summary": {
            "http_ok": http_ok if http_checks else None,
            "smoke_ok": smoke_ok if mode == "preflight" else None,
            "cleanup_ok": cleanup_ok,
            "checks_total": len(smoke_checks),
            "checks_passed": sum(1 for c in smoke_checks if isinstance(c, dict) and c.get("ok")),
            "external_network_attempts": len(acc.external_attempts) if acc is not None else 0,
            "acceptance": False,
            "exit_code": exit_code,
        },
        "failures": failures,
    }
    if fatal:
        report["fatal_traceback"] = fatal_traceback
    write_error = _persist_report(args.report, report)
    if write_error:
        report["status"] = "failed"
        report["summary"]["exit_code"] = EXIT_FAILED
        report["failures"].append({"check": "report.write", "message": write_error})
        exit_code = EXIT_FAILED
        print("report write failed: " + write_error, file=sys.stderr)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
