"""Deterministic dashboard persistence and access-control regression tests."""
import base64
import importlib
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import uptime_monitor


class DashboardTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "Gunicorn runs on Unix")
    def test_gunicorn_entry_point(self):
        self.check_gunicorn([])

    @unittest.skipIf(os.name == "nt", "Gunicorn runs on Unix")
    def test_gunicorn_preloaded_entry_point(self):
        self.check_gunicorn(["--preload"])

    def check_gunicorn(self, extra_args):
        with tempfile.TemporaryDirectory() as tmp:
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            env = dict(os.environ, DATA_DIR=tmp, PORT=str(port),
                       DASHBOARD_PASSWORD="local-gunicorn-test-password",
                       WEBHOOK_URL="", SITES="http://127.0.0.1:1", CHECK_INTERVAL_SECONDS="1")
            with tempfile.TemporaryFile() as output:
                process = subprocess.Popen(
                    [sys.executable, "-m", "gunicorn", "--config", "gunicorn.conf.py",
                     *extra_args, "web_app:application"],
                    env=env, stdout=output, stderr=output)
                try:
                    base = f"http://127.0.0.1:{port}"
                    deadline = time.monotonic() + 15
                    while True:
                        try:
                            with urlopen(base + "/healthz", timeout=1) as response:
                                self.assertTrue(json.load(response)["healthy"])
                            break
                        except OSError:
                            if process.poll() is not None or time.monotonic() >= deadline:
                                output.seek(0)
                                self.fail(output.read().decode())
                            time.sleep(0.1)
                    with self.assertRaises(HTTPError) as denied:
                        urlopen(base + "/api/status", timeout=2)
                    self.assertEqual(denied.exception.code, 401)
                    denied.exception.close()
                    auth = base64.b64encode(b"admin:local-gunicorn-test-password").decode()
                    with urlopen(Request(base + "/api/status", headers={"Authorization": "Basic " + auth}),
                                 timeout=2) as response:
                        self.assertEqual(len(json.load(response)["sites"]), 1)
                    # Require completed cycles in the serving process, beyond the initial health response.
                    deadline = time.monotonic() + 10
                    completed = None
                    while time.monotonic() < deadline:
                        with urlopen(Request(base + "/api/status", headers={"Authorization": "Basic " + auth}),
                                     timeout=2) as response:
                            data = json.load(response)
                        if data["last_cycle"] and data["last_cycle"] != completed:
                            if completed is not None:
                                break
                            completed = data["last_cycle"]
                        time.sleep(0.1)
                    else:
                        self.fail("The Gunicorn worker did not complete two monitoring cycles")
                    with urlopen(base + "/healthz", timeout=2) as response:
                        self.assertTrue(json.load(response)["healthy"])
                finally:
                    process.terminate()
                    process.wait(timeout=25)

    def test_persistence_and_authentication(self):
        with tempfile.TemporaryDirectory() as tmp:
            password = secrets.token_hex(4)[:7]
            env = dict(DATA_DIR=tmp, DASHBOARD_PASSWORD=password,
                       CHECK_INTERVAL_SECONDS="1", FAILURE_THRESHOLD="2",
                       SITES="https://test.invalid", WEBHOOK_URL="")
            outcomes = iter([503, 503, 503, 200, 200])

            def probe(url):
                code = next(outcomes, 200)
                return uptime_monitor.Result(code, 12, "HTTP 503" if code == 503 else "", time.time())

            with patch.dict(os.environ, env), patch.object(uptime_monitor, "exchange", side_effect=probe):
                import web_app
                app = web_app
                self.assertIsNone(app.WORKER)
                app.start_monitor()
                try:
                    deadline = time.monotonic() + 10
                    while len(app.snapshot()["alerts"]) < 2 and time.monotonic() < deadline:
                        time.sleep(0.05)
                    data = app.snapshot()
                    self.assertEqual([a["event"] for a in data["alerts"]], ["site_up", "site_down"])
                    self.assertEqual(data["sites"][0]["status"], "UP")
                    self.assertGreaterEqual(data["alerts"][0]["downtime_seconds"], 1)
                    self.assertTrue(data["healthy"])
                    statuses = []
                    def call(path, auth=""):
                        return b"".join(app.application(
                            dict(PATH_INFO=path, REQUEST_METHOD="GET", HTTP_AUTHORIZATION=auth),
                            lambda status, headers: statuses.append((status, dict(headers)))))
                    self.assertEqual(json.loads(call("/healthz")), {"healthy": True})
                    with patch.object(app, "PROGRESS_AT", time.monotonic() - 10000):
                        self.assertEqual(json.loads(call("/healthz")), {"healthy": False})
                        self.assertEqual(statuses[-1][0], "503 Service Unavailable")
                    with patch.object(app.WORKER, "is_alive", return_value=False):
                        self.assertEqual(json.loads(call("/healthz")), {"healthy": False})
                        self.assertEqual(statuses[-1][0], "503 Service Unavailable")
                    call("/api/status")
                    self.assertEqual(statuses[-1][0], "401 Unauthorized")
                    auth = "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()
                    self.assertEqual(len(json.loads(call("/api/status", auth))["alerts"]), 2)
                    self.assertIn(b"Uptime Monitor", call("/", auth))
                    self.assertEqual(statuses[-1][1]["Cache-Control"], "no-store")
                    self.assertIn(b"refresh", call("/dashboard.js", auth))
                    call("/", "Basic invalid")
                    self.assertEqual(statuses[-1][0], "401 Unauthorized")
                finally:
                    app.shutdown()
                    for handler in list(app.LOG.handlers):
                        handler.close()
                        app.LOG.removeHandler(handler)
                # Reopen the app using the same disk. Healthy probes must not duplicate recovery.
                app = importlib.reload(app)
                app.start_monitor()
                try:
                    deadline = time.monotonic() + 5
                    while app.snapshot()["sites"][0]["checked_at"] == data["sites"][0]["checked_at"] and time.monotonic() < deadline:
                        time.sleep(0.1)
                    self.assertEqual(len(app.snapshot()["alerts"]), 2)
                    self.assertEqual(app.snapshot()["sites"][0]["status"], "UP")
                    log_text = (app.DATA / "uptime_monitor.log").read_text(encoding="utf-8")
                    self.assertEqual(log_text.count("| Back up after "), 1)
                finally:
                    app.shutdown()
                    for handler in list(app.LOG.handlers):
                        handler.close()
                        app.LOG.removeHandler(handler)
                    sys.modules.pop("web_app", None)


if __name__ == "__main__":
    unittest.main()
