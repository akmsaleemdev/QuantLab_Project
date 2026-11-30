"""Concurrent HTTP uptime checks. Run with --help for command-line options."""
from __future__ import annotations

import argparse
import http.client
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Event
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

VERSION = "uptime-monitor/1.0"
DEFAULTS = ("https://www.google.com", "https://www.github.com", "https://www.cloudflare.com")
TIMEOUT = 10


def stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def hostname(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


def valid_url(value: object, key: str) -> str:
    if isinstance(value, str) and not re.search(r"[\s\\\x00-\x1f\x7f]", value):
        try:
            u = urlsplit(value)
            if (u.scheme in ("http", "https") and u.hostname and u.port != 0
                    and u.username is None and "#" not in value):
                return value
        except ValueError:
            pass
    raise ValueError(f"{key} requires an absolute HTTP(S) URL without credentials or fragment")


@dataclass(frozen=True)
class Config:
    sites: tuple[str, ...]
    interval: int
    threshold: int
    hook: str

    @classmethod
    def load(cls, read_env_file: bool = True) -> Config:
        path = Path("config.json")
        data = json.loads(path.read_text("utf-8-sig")) if path.exists() else {}
        keys = {"SITES", "CHECK_INTERVAL_SECONDS", "FAILURE_THRESHOLD"}
        if not isinstance(data, dict) or data.keys() - keys:
            raise ValueError("config.json requires an object with supported configuration keys")
        raw = os.environ.get("SITES")
        sites = raw.split(",") if raw is not None else data.get("SITES", list(DEFAULTS))
        if not isinstance(sites, list) or not sites:
            raise ValueError("SITES requires at least one URL")
        urls = tuple(valid_url(s.strip() if isinstance(s, str) else s, "SITES") for s in sites)
        if len(set(urls)) != len(urls):
            raise ValueError("SITES contains duplicate URLs")

        def integer(key: str, default: int) -> int:
            value = str(os.environ.get(key, data.get(key, default)))
            if not re.fullmatch(r"[1-9][0-9]{0,9}", value) or int(value) > 2147483647:
                raise ValueError(f"{key} must be a positive 32-bit integer")
            return int(value)

        hook = os.environ.get("WEBHOOK_URL")
        env_file = Path(".env")
        if hook is None and read_env_file and env_file.is_file():
            for line in env_file.read_text("utf-8-sig").splitlines():
                key, sep, value = line.partition("=")
                if sep and key.strip() == "WEBHOOK_URL":
                    hook = value.strip()
                    break
        return cls(urls, integer("CHECK_INTERVAL_SECONDS", 300), integer("FAILURE_THRESHOLD", 2),
                   valid_url(hook, "WEBHOOK_URL") if hook else "")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: object) -> None:
        return None


def http_worker() -> None:
    """One isolated exchange so DNS and stalled headers share the same outer deadline."""
    url, payload = json.load(sys.stdin)
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {"User-Agent": VERSION}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=body, headers=headers)
    start = time.monotonic()
    code, error = None, ""
    try:
        with build_opener(NoRedirect()).open(req, timeout=TIMEOUT) as response:
            code = response.status
    except HTTPError as exc:
        with exc:
            code = exc.code
    except (OSError, URLError, http.client.HTTPException, ValueError) as exc:
        error = str(getattr(exc, "reason", exc))
    if code is not None and (code >= 400 or (body is not None and not 200 <= code < 300)):
        error = f"HTTP {code}"
    print(json.dumps([code, round((time.monotonic() - start) * 1000), error]))


@dataclass(frozen=True)
class Result:
    code: int | None
    ms: int
    error: str
    at: float


def exchange(url: str, payload: dict | None = None) -> Result:
    start = time.monotonic()
    try:
        run = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--http-worker"],
                             input=json.dumps([url, payload]), capture_output=True, text=True,
                             timeout=TIMEOUT, check=True)
        code, ms, error = json.loads(run.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        code, ms = None, round((time.monotonic() - start) * 1000)
        error = "Timeout after 10 s" if isinstance(exc, subprocess.TimeoutExpired) else type(exc).__name__
    return Result(code, ms, " ".join(error.splitlines()), time.time())


@dataclass
class Site:
    total: int = 0
    good: int = 0
    failures: int = 0
    down: bool = False
    changed: int | None = None

    def observe(self, url: str, result: Result, threshold: int, shared: bool) -> dict | None:
        self.total += 1
        at = int(result.at)
        common = dict(site=hostname(url), url=url, status_code=result.code, monitor=VERSION)
        if result.error:
            if shared:
                self.failures = 0
                return None
            self.failures += 1
            if not self.down and self.failures >= threshold:
                self.down, self.changed = True, at
                return dict(common, event="site_down", consecutive_failures=self.failures,
                            error=result.error, detected_at=stamp(at))
        else:
            self.good += 1
            self.failures = 0
            if self.down:
                seconds = max(0, at - int(self.changed))
                self.down, self.changed = False, at
                return dict(common, event="site_up", response_ms=result.ms,
                            downtime_seconds=seconds, recovered_at=stamp(at))
        return None


def deliver(cfg: Config, payload: dict, log: logging.Logger, stop: Event) -> bool:
    if not cfg.hook:
        log.info("alert | %s", json.dumps(payload))
        return True
    for attempt in range(1, 5):
        result = exchange(cfg.hook, payload)
        if not result.error:
            return True
        # Transport exceptions may contain a secret request target.
        log.error("webhook | %s | attempt %d/4 | %s", payload["event"], attempt,
                  f"HTTP {result.code}" if result.code else "Transport error")
        if attempt < 4 and stop.wait(2 ** (attempt - 1)):
            break
    return False


def supports_color() -> bool:
    if not sys.stdout.isatty() or "NO_COLOR" in os.environ:
        return False
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        try:
            handle = wintypes.HANDLE(msvcrt.get_osfhandle(sys.stdout.fileno()))
        except (OSError, ValueError):
            return False
        mode = wintypes.DWORD()
        if not ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(mode.value & 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    return os.environ.get("TERM") != "dumb"


def color(text: str, rgb: str) -> str:
    if not supports_color():
        return text
    return f"\033[38;2;{rgb}m{text}\033[0m"


def monitor(cfg: Config, args: argparse.Namespace, log: logging.Logger, stop: Event) -> int:
    states = {url: Site() for url in cfg.sites}
    labels = {u: hostname(u) if sum(hostname(v) == hostname(u) for v in states) == 1
              else u for u in states}
    width = max(4, *(len(s) for s in labels.values()))
    slate = "134;148;164"
    banner = ["Website Uptime Monitor  /  1.0", f"Interval  {cfg.interval} s",
              f"Alerts    {urlsplit(cfg.hook).hostname + '/***' if cfg.hook else 'Local log'}"]
    n = max(map(len, banner)) + 2
    print(color("\n".join(["┌" + "─" * n + "┐", *(f"│ {s:<{n-2}} │" for s in banner),
                           "└" + "─" * n + "┘"]), slate), flush=True)
    cycles = 0
    log.info("monitor | Started")
    try:
        if args.test_webhook:
            if not cfg.hook:
                raise ValueError("--test-webhook requires WEBHOOK_URL")
            sample = dict(event="site_down", site="example.invalid", url="https://example.invalid",
                          consecutive_failures=cfg.threshold, status_code=503, error="HTTP 503",
                          detected_at=stamp(time.time()), monitor=VERSION)
            ok = deliver(cfg, sample, log, stop)
            print("Sample delivered." if ok else "Sample delivery failed.")
            return int(not ok)
        with ThreadPoolExecutor(max_workers=len(states)) as pool:
            while not stop.is_set():
                start = time.monotonic()
                results = list(pool.map(exchange, states))
                shared = len(states) > 1 and all(r.error for r in results)
                if shared:
                    log.warning("monitor | Possible local network issue | All probes failed")
                alerts = []
                print(color("─" * (width + 60), slate))
                print(f"{'Site':<{width}}  Status  Code  Latency    Uptime %  Last Change (UTC)")
                for (url, state), r in zip(states.items(), results):
                    alert = state.observe(url, r, cfg.threshold, shared)
                    note = r.error
                    if alert:
                        alerts.append(alert)
                        if state.down:
                            note += " | Service degraded"
                        else:
                            m, s = divmod(alert["downtime_seconds"], 60)
                            note = f"Service restored after {m}m {s}s"
                    status = "DOWN" if state.down else "WARN" if r.error else "UP"
                    level = {"DOWN": logging.ERROR, "WARN": logging.WARNING, "UP": logging.INFO}[status]
                    log.log(level, "%s | %-4s | %s | %d ms%s", labels[url], status, r.code or "-",
                            r.ms, f" | {note}" if note else "")
                    tint = {"DOWN": "180;81;86", "WARN": "202;161;93", "UP": "117;177;146"}[status]
                    print(f"{labels[url]:<{width}}  {color(status.ljust(6), tint)}  "
                          f"{str(r.code or '-'):<4}  {str(r.ms)+' ms':<9}  "
                          f"{100*state.good/state.total:7.2f}%  {stamp(state.changed) if state.changed else '-'}")
                sys.stdout.flush()
                cycles += 1
                for alert in alerts:
                    if not stop.is_set():
                        deliver(cfg, alert, log, stop)
                if args.once or stop.wait(max(0, cfg.interval - (time.monotonic() - start))):
                    break
        return 0
    finally:
        summary = f"Stopped | {cycles} cycles | {sum(s.total for s in states.values())} checks"
        log.info("monitor | %s", summary)
        print(summary, flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--once", action="store_true", help="run one cycle")
    modes.add_argument("--test-webhook", action="store_true", help="send a sample down alert")
    args = parser.parse_args()
    cfg = Config.load()
    # Legacy Windows pipe encodings cannot represent the banner.
    if sys.stdout.encoding and not "┌".encode(sys.stdout.encoding, "ignore"):
        sys.stdout.reconfigure(encoding="utf-8")
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    handler = RotatingFileHandler("uptime_monitor.log", maxBytes=1048576, backupCount=3, encoding="utf-8")
    formatter = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%Y-%m-%d %H:%M:%S")
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    log = logging.getLogger("uptime")
    log.setLevel(logging.INFO)
    log.addHandler(handler)
    try:
        return monitor(cfg, args, log, stop)
    finally:
        log.removeHandler(handler)
        handler.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["--http-worker"]:
        http_worker()
    else:
        try:
            sys.exit(main())
        except (ValueError, OSError) as problem:
            sys.exit(f"Startup or I/O error: {problem}")
