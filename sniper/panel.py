"""Local read-only HTTP panel. Never expose the output directory over HTTP."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit
import webbrowser

from .tape import line


class Panel:
    def __init__(self, port):
        self.payload = b"{}"
        self.started = False
        page = Path(__file__).with_name("index.html").read_bytes()
        panel = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = urlsplit(self.path).path
                if path == "/":
                    data, mime = page, "text/html"
                elif path == "/api/state":
                    data, mime = panel.payload, "application/json"
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", mime + "; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; script-src 'unsafe-inline'; "
                                 "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/"

    def start(self, auto_open=False):
        Thread(target=self.server.serve_forever, daemon=True).start()
        self.started = True
        print(f"Панель   {self.url}", flush=True)
        if auto_open:
            Thread(target=webbrowser.open, args=(self.url,), daemon=True).start()

    def update(self, state):
        self.payload = line(state).encode("utf-8")

    def close(self):
        if self.started:
            self.server.shutdown()
        self.server.server_close()
