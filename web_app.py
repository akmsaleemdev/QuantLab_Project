"""Render WSGI app. Run exactly one Gunicorn worker with multiple HTTP threads."""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import os
import signal
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict
from logging.handlers import RotatingFileHandler
from pathlib import Path

from uptime_monitor import Config, Site, deliver, exchange, hostname, stamp

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("DATA_DIR", ROOT / "data"))
PASSWORD = os.environ.get("DASHBOARD_PASSWORD")
if PASSWORD is None and (ROOT / ".env").is_file():
    for line in (ROOT / ".env").read_text("utf-8-sig").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == "DASHBOARD_PASSWORD":
            PASSWORD = value.strip()
            break
if not PASSWORD:
    raise ValueError("DASHBOARD_PASSWORD must be set")
CFG = Config.load(read_env_file=False)
DATA.mkdir(parents=True, exist_ok=True)
DB = DATA / "monitor.sqlite3"
STOP = threading.Event()
WORKER: threading.Thread | None = None
PROGRESS_AT = 0.0
START_LOCK = threading.Lock()
LOG = logging.getLogger("web-monitor")
LOG.setLevel(logging.INFO)
file_handler = RotatingFileHandler(DATA / "uptime_monitor.log", maxBytes=1048576,
                                   backupCount=3, encoding="utf-8")
formatter = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s",
                              "%Y-%m-%d %H:%M:%S")
formatter.converter = time.gmtime
for handler in (file_handler, logging.StreamHandler()):
    handler.setFormatter(formatter)
    LOG.addHandler(handler)


@contextmanager
def connect():
    db = sqlite3.connect(DB, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()


with connect() as db:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS sites (
            url TEXT PRIMARY KEY, state TEXT NOT NULL, result TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS alerts (
            id INTEGER PRIMARY KEY, payload TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY, value TEXT NOT NULL
        );
    """)


def run_monitor() -> None:
    """Persist each complete cycle atomically, including state and transition alerts."""
    global PROGRESS_AT
    LOG.info("monitor | Started")
    try:
        with connect() as db:
            stored = {r["url"]: json.loads(r["state"]) for r in db.execute("SELECT * FROM sites")}
        states = {url: Site(**stored[url]) if url in stored else Site() for url in CFG.sites}
        with ThreadPoolExecutor(max_workers=len(states)) as pool:
            while not STOP.is_set():
                start = time.monotonic()
                results = list(pool.map(exchange, states))
                shared = len(states) > 1 and all(r.error for r in results)
                alerts = []
                if shared:
                    LOG.warning("monitor | Possible local network issue | All probes failed")
                with connect() as db:
                    for (url, state), result in zip(states.items(), results):
                        alert = state.observe(url, result, CFG.threshold, shared)
                        status = "DOWN" if state.down else "WARN" if result.error else "UP"
                        level = logging.ERROR if state.down else logging.WARNING if result.error else logging.INFO
                        detail = result.error
                        if alert and alert["event"] == "site_up":
                            minutes, seconds = divmod(alert["downtime_seconds"], 60)
                            detail = f"Back up after {minutes}m {seconds}s"
                        LOG.log(level, "%s | %-4s | %s | %s ms%s",
                                hostname(url), status, result.code or "-", result.ms,
                                f" | {detail}" if detail else "")
                        if alert:
                            alerts.append(alert)
                            db.execute("INSERT INTO alerts(payload) VALUES (?)", (json.dumps(alert),))
                            LOG.info("alert | %s | %s", hostname(url), alert["event"])
                        db.execute("INSERT OR REPLACE INTO sites VALUES (?, ?, ?)",
                                   (url, json.dumps(asdict(state)), json.dumps(asdict(result))))
                    db.execute("INSERT OR REPLACE INTO metadata VALUES ('last_cycle', ?)",
                               (str(time.time()),))
                    # Bound dashboard history while retaining the newest 10,000 events.
                    db.execute("DELETE FROM alerts WHERE id NOT IN "
                               "(SELECT id FROM alerts ORDER BY id DESC LIMIT 10000)")
                PROGRESS_AT = time.monotonic()
                if CFG.hook:
                    for alert in alerts:
                        if not STOP.is_set():
                            deliver(CFG, alert, LOG, STOP)
                if STOP.wait(max(0, CFG.interval - (time.monotonic() - start))):
                    break
    except Exception:
        LOG.exception("monitor | Cycle processing failed")
    finally:
        LOG.info("monitor | Stopped")
        STOP.set()


def start_monitor() -> None:
    """Start inside the serving process, after Gunicorn has forked its worker."""
    global WORKER, PROGRESS_AT
    with START_LOCK:
        if WORKER is not None and WORKER.is_alive():
            return
        STOP.clear()
        PROGRESS_AT = time.monotonic()
        WORKER = threading.Thread(target=run_monitor, name="uptime-checks", daemon=True)
        WORKER.start()


def request_stop(*_: object) -> None:
    STOP.set()


def shutdown() -> None:
    STOP.set()
    if WORKER is not None:
        WORKER.join(timeout=20)


def snapshot() -> dict:
    with connect() as db:
        rows = {r["url"]: r for r in db.execute("SELECT * FROM sites")}
        alerts = [json.loads(r["payload"]) for r in db.execute(
            "SELECT payload FROM alerts ORDER BY id DESC LIMIT 100")]
        last = db.execute("SELECT value FROM metadata WHERE key='last_cycle'").fetchone()
    sites = []
    for url in CFG.sites:
        row = rows.get(url)
        if row is None:
            sites.append(dict(url=url, site=hostname(url), status="PENDING"))
            continue
        state, result = json.loads(row["state"]), json.loads(row["result"])
        sites.append(dict(url=url, site=hostname(url),
                          status="DOWN" if state["down"] else "WARN" if result["error"] else "UP",
                          status_code=result["code"], response_ms=result["ms"],
                          uptime=round(100 * state["good"] / state["total"], 2),
                          last_change=stamp(state["changed"]) if state["changed"] is not None else None,
                          checked_at=stamp(result["at"]), error=result["error"]))
    last_cycle = float(last["value"]) if last else None
    # Include bounded optional webhook retries when evaluating coordinator freshness.
    healthy = WORKER is not None and WORKER.is_alive() and not STOP.is_set() and (
        time.monotonic() - PROGRESS_AT < CFG.interval + 60 * len(CFG.sites) + 30)
    return dict(sites=sites, alerts=alerts, interval=CFG.interval,
                last_cycle=stamp(last_cycle) if last_cycle else None, healthy=healthy)


def authorized(environ: dict) -> bool:
    value = environ.get("HTTP_AUTHORIZATION", "")
    if not value.startswith("Basic "):
        return False
    try:
        credentials = base64.b64decode(value[6:], validate=True).decode("utf-8")
    except (ValueError, UnicodeError, binascii.Error):
        return False
    user, sep, password = credentials.partition(":")
    return bool(sep and hmac.compare_digest(user.encode(), b"admin") and
                hmac.compare_digest(password.encode(), PASSWORD.encode()))


def application(environ: dict, start_response):
    path = environ.get("PATH_INFO", "/")
    headers = [("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
               ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer")]
    if environ["REQUEST_METHOD"] != "GET":
        status, body, mime = "405 Method Not Allowed", b"GET required", "text/plain"
        headers.append(("Allow", "GET"))
    elif path != "/healthz" and not authorized(environ):
        status, body, mime = "401 Unauthorized", b"Dashboard login required", "text/plain"
        headers.append(("WWW-Authenticate", 'Basic realm="Uptime Monitor", charset="UTF-8"'))
    elif path in ("/healthz", "/api/status"):
        data = snapshot()
        status = "200 OK" if data["healthy"] or path == "/api/status" else "503 Service Unavailable"
        body = json.dumps({"healthy": data["healthy"]} if path == "/healthz" else data).encode()
        mime = "application/json"
    elif path == "/":
        status, body, mime = "200 OK", (ROOT / "dashboard.html").read_bytes(), "text/html; charset=utf-8"
        headers.append(("Content-Security-Policy", "default-src 'self'; script-src 'self'; "
                        "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"))
    elif path == "/dashboard.js":
        status, body, mime = "200 OK", (ROOT / "dashboard.js").read_bytes(), "text/javascript"
    else:
        status, body, mime = "404 Not Found", b"Not found", "text/plain"
    start_response(status, headers + [("Content-Type", mime), ("Content-Length", str(len(body)))])
    return [body]


if __name__ == "__main__":
    from wsgiref.simple_server import make_server

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    start_monitor()
    with make_server("127.0.0.1", int(os.environ.get("PORT", "8000")), application) as server:
        server.timeout = 0.5
        print("Dashboard at http://127.0.0.1:8000 (user admin)", flush=True)
        try:
            while not STOP.is_set():
                server.handle_request()
        finally:
            shutdown()
