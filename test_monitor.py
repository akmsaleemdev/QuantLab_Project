"""Offline acceptance test. Set PWSH to a pwsh executable to test PowerShell too."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def verify(command: list[str], powershell: bool) -> None:
    codes = [503, 200, 503, 503, 503, 200, 200, 503, 503, 200]
    seen = []
    posts = []
    delivery_cycles = []
    delivery_times = []
    arrivals = threading.Barrier(2)
    overlaps = []
    reject = False

    class Receiver(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/probe":
                seen.append(time.monotonic())
                code = codes[min(len(seen), len(codes)) - 1]
            else:
                code = 200
            try:
                arrivals.wait(timeout=4)
                overlaps.append(True)
            except threading.BrokenBarrierError:
                pass
            if self.path == "/control" and len(seen) in (8, 9):
                code = 503
            self.send_response(code)
            self.end_headers()

        def do_POST(self):
            assert self.headers.get_content_type() == "application/json"
            posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            delivery_cycles.append(len(seen))
            delivery_times.append(time.monotonic())
            self.send_response(503 if reject else 204)
            self.end_headers()

        def log_message(self, *_):
            pass

    with ExitStack() as resources:
        server = resources.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver))
        tmp = resources.enter_context(tempfile.TemporaryDirectory())
        threading.Thread(target=server.serve_forever, daemon=True).start()
        resources.callback(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        env = dict(os.environ, CHECK_INTERVAL_SECONDS="1",
                   FAILURE_THRESHOLD="2", SITES=f"{base}/probe,{base}/control", NO_COLOR="1")
        env.pop("WEBHOOK_URL", None)
        Path(tmp, ".env").write_text(f"WEBHOOK_URL={base}/private-hook\n", encoding="utf-8")
        log = Path(tmp, "uptime_monitor.log")
        for i in range(4):
            Path(str(log) + (f".{i}" if i else "")).write_bytes(bytes([65+i]) * 1048576)
        capture = Path(tmp, "console.txt")
        with capture.open("wb") as out:
            proc = subprocess.Popen(command, cwd=tmp, env=env, stdout=out, stderr=out)
            try:
                deadline = time.monotonic() + 50
                content = ""
                while time.monotonic() < deadline and proc.poll() is None:
                    if not seen:
                        # Windows readers can lock the seeded file during startup rotation.
                        time.sleep(0.1)
                        continue
                    try:
                        content = log.read_text(encoding="utf-8")
                    except FileNotFoundError:
                        # Rotation renames the active file before creating its successor.
                        time.sleep(0.1)
                        continue
                    if content.count("/control |") >= 10:
                        break
                    time.sleep(0.1)
                assert proc.poll() is None and content.count("/control |") >= 10, capture.read_text("utf-8")
            finally:
                proc.terminate()
                proc.wait(timeout=20)
        assert len(overlaps) >= 20
        assert [p["event"] for p in posts] == ["site_down", "site_up"], posts
        assert delivery_cycles == [4, 6], delivery_cycles
        down, up = posts
        assert down["consecutive_failures"] == 2 and down["status_code"] == 503
        assert down["error"] == "HTTP 503" and up["status_code"] == 200
        assert down["url"] == up["url"] == base + "/probe"
        parse = lambda value: datetime.fromisoformat(value.replace("Z", "+00:00"))
        duration = (parse(up["recovered_at"]) - parse(down["detected_at"])).total_seconds()
        assert up["downtime_seconds"] == duration and duration >= 1
        assert content.count("Possible local network issue") == 2
        assert content.count("/probe |") == content.count("/control |") == 10
        assert content.count("Service restored") == content.count("Service degraded") == 1
        assert Path(str(log) + ".3").read_bytes() == b"C" * 1048576
        assert len(list(Path(tmp).glob("uptime_monitor.log.*"))) == 3
        assert b"/private-hook" not in capture.read_bytes() and b"\x1b" not in capture.read_bytes()

        result = subprocess.run(command + ["-Once" if powershell else "--once"], cwd=tmp,
                                env=env, capture_output=True, timeout=30)
        assert result.returncode == 0 and b"1 cycles | 2 checks" in result.stdout, result
        assert "monitor | Stopped" in log.read_text("utf-8")
        reject = True
        env["WEBHOOK_URL"] = base + "/private-hook"
        Path(tmp, ".env").write_text("WEBHOOK_URL=invalid\n", encoding="utf-8")
        result = subprocess.run(command + ["-TestWebhook" if powershell else "--test-webhook"],
                                cwd=tmp, env=env, capture_output=True, timeout=40)
        assert result.returncode == 1 and b"Sample delivery failed" in result.stdout, result
        assert len(posts) == 6 and all(p["site"] == "example.invalid" for p in posts[2:])
        for index, delay in enumerate((1, 2, 4), start=2):
            assert delivery_times[index+1] - delivery_times[index] >= delay - 0.1
        assert log.read_text("utf-8").count("webhook | site_down | attempt") == 4
    print(f"PASS  {Path(command[0]).name}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--powershell", action="store_true", help="require the PowerShell test as well")
    args = parser.parse_args()
    verify([sys.executable, str(ROOT / "uptime_monitor.py")], False)
    pwsh = os.environ.get("PWSH") or shutil.which("pwsh")
    if pwsh:
        verify([pwsh, "-NoProfile", "-File", str(ROOT / "Uptime-Monitor.ps1")], True)
    elif args.powershell:
        sys.exit("PowerShell 7 required. Set PWSH or add pwsh to PATH.")
