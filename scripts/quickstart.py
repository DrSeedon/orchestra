#!/usr/bin/env python3
"""Run the local Orchestra demo with a disposable Git project and no live app."""

import argparse
import hmac
import json
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.local_git import init_local_git, run_local_git

LOOPBACK = "127.0.0.1"
ASSETS = Path(__file__).resolve().with_name("quickstart_assets")
FILES = {
    "/": ("dashboard.html", "text/html; charset=utf-8"),
    "/login": ("login.html", "text/html; charset=utf-8"),
    "/demo.css": ("demo.css", "text/css; charset=utf-8"),
    "/demo.js": ("demo.js", "text/javascript; charset=utf-8"),
}
SOURCE = "def qualifies_for_free_shipping(subtotal_cents):\n    return subtotal_cents > 5000\n"
TESTS = '''import unittest

from shipping import qualifies_for_free_shipping


class ShippingTests(unittest.TestCase):
    def test_orders_below_50_pay_shipping(self):
        self.assertFalse(qualifies_for_free_shipping(4999))

    def test_orders_above_50_qualify(self):
        self.assertTrue(qualifies_for_free_shipping(5001))
'''
REGRESSION = '''
    def test_order_of_exactly_50_qualifies(self):
        self.assertTrue(qualifies_for_free_shipping(5000))
'''


class DemoProject:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.state = {"phase": "ready", "red": "", "green": "", "diff": ""}
        self.write("shipping.py", SOURCE)
        self.write("test_shipping.py", TESTS)
        init_local_git(path)
        run_local_git(path, "add", "--", "shipping.py", "test_shipping.py")
        run_local_git(path, "commit", "-m", "Add shipping eligibility rule")
        run_local_git(path, "switch", "-c", "fix/free-shipping")

    def write(self, name, content):
        (self.path / name).write_text(content, encoding="utf-8")

    def advance(self, action):
        # Requests can arrive from multiple tabs. A successful step is safe to replay.
        with self.lock:
            if action == "test" and self.state["phase"] == "ready":
                self.write("test_shipping.py", TESTS + REGRESSION)
                report = self.run_tests(expect_failure=True)
                self.state.update(phase="red", red=report)
            elif action == "fix" and self.state["phase"] == "red":
                self.write("shipping.py", SOURCE.replace("> 5000", ">= 5000"))
                report = self.run_tests(expect_failure=False)
                diff = run_local_git(self.path, "diff", "--no-ext-diff", "--no-color", "HEAD", "--")
                self.state.update(phase="green", green=report, diff=diff)
            return self.state.copy()

    def run_tests(self, *, expect_failure):
        result = subprocess.run(
            [sys.executable, "-B", "-S", "-m", "unittest", "-v", "test_shipping"],
            env={"HOME": str(self.path), "LC_ALL": "C"}, cwd=self.path,
            capture_output=True, text=True, timeout=10,
        )
        report = result.stderr + result.stdout
        if expect_failure:
            if result.returncode == 1 and "FAIL: test_order_of_exactly_50_qualifies" in report:
                return report
        elif result.returncode == 0:
            return report
        raise RuntimeError(f"Unexpected result from the demo test (exit {result.returncode})\n{report}")


class DemoServer(ThreadingHTTPServer):
    daemon_threads = False  # Finish request work before removing the disposable repository.

    def __init__(self, port):
        super().__init__((LOOPBACK, port), DemoHandler, bind_and_activate=False)
        self.access_code = secrets.token_urlsafe(18)
        self.session = secrets.token_urlsafe(32)
        try:
            self.server_bind()
            self.server_activate()
        except BaseException:
            self.server_close()
            raise
        self.host = f"{LOOPBACK}:{self.server_port}"
        self.url = f"http://{self.host}"
        self.cookie_name = f"orchestra_demo_{self.server_port}"

    def server_bind(self):
        # HTTPServer.server_bind calls getfqdn, which may consult DNS.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


class DemoHandler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, _format, *args):
        pass

    def reply(self, status, body=b"", content_type="text/plain; charset=utf-8", **headers):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                         "style-src 'self'; img-src data:; connect-src 'self'; "
                         "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def authenticated(self):
        name = self.server.cookie_name
        values = []
        for part in self.headers.get("Cookie", "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == name:
                values.append(value)
        return len(values) == 1 and hmac.compare_digest(values[0].encode(), self.server.session.encode())

    def valid_host(self):
        return self.headers.get_all("Host") == [self.server.host]

    def send_state(self, action=None):
        try:
            state = self.server.project.advance(action)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            print(f"Demo step failed: {exc}", file=sys.stderr, flush=True)
            self.reply(500, b"Demo step failed. See the terminal for details, then retry.")
            return
        self.reply(200, json.dumps(state).encode(), "application/json")

    def do_GET(self):
        if not self.valid_host():
            self.reply(403)
            return
        path = self.path.partition("?")[0]
        if path == "/" and not self.authenticated():
            self.reply(303, Location="/login")
        elif path == "/api/state":
            if self.authenticated():
                self.send_state()
            else:
                self.reply(401)
        elif path in self.server.asset_payloads:
            body, content_type = self.server.asset_payloads[path]
            self.reply(200, body, content_type)
        else:
            self.reply(404)

    def do_POST(self):
        if not self.valid_host() or self.headers.get_all("Origin") != [self.server.url]:
            self.reply(403)
            return
        if self.path == "/login":
            self.login()
        elif self.path in ("/api/test", "/api/fix"):
            if self.authenticated():
                self.send_state(self.path.removeprefix("/api/"))
            else:
                self.reply(401)
        else:
            self.reply(404)

    def login(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not 0 < length <= 1024 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
            self.reply(400)
            return
        form = parse_qs(self.rfile.read(length).decode("utf-8", errors="replace"))
        code = form.get("code", [""])[0].encode()
        if not hmac.compare_digest(code, self.server.access_code.encode()):
            self.reply(303, Location="/login?failed=1")
            return
        cookie = f"{self.server.cookie_name}={self.server.session}; Path=/; HttpOnly; SameSite=Strict"
        self.reply(303, Location="/", Set_Cookie=cookie)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", required=True, help="Run the interactive demo")
    parser.add_argument("--port", type=int, default=0, help="Loopback port (default: choose a free port)")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")

    stopping = False

    def stop(_signal, _frame):
        nonlocal stopping
        if not stopping:
            stopping = True
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    try:
        with tempfile.TemporaryDirectory(prefix="orchestra-demo-") as temporary, DemoServer(args.port) as server:
            server.asset_payloads = {route: ((ASSETS / file).read_bytes(), content_type)
                                     for route, (file, content_type) in FILES.items()}
            server.project = DemoProject(Path(temporary))
            print(f"Open {server.url}/login\nTemporary access code: {server.access_code}\n"
                  "Press Ctrl+C to stop the demo and remove its temporary repository.", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, RuntimeError) as exc:
        print(f"Quickstart failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
