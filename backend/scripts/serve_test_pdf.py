"""Serve the generated 34-page scheme so the browser page can read its bytes.

The live UI needs a real ``File`` in the upload input. Chromium cannot read the
local disk from a page, so this loopback server exposes exactly one file with a
permissive CORS header; nothing else on the machine is served.

    .venv/Scripts/python.exe scripts/serve_test_pdf.py <file> [port]
"""

from __future__ import annotations

import http.server
import socketserver
import sys
from pathlib import Path

FILE = Path(sys.argv[1]).resolve()
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8899


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        name = self.path.split("?")[0]
        target = FILE if name in ("/scheme.pdf", "/") else (FILE.parent / name.lstrip("/"))
        if not target.is_file() or FILE.parent not in target.parents:
            self.send_error(404)
            return
        body = target.read_bytes()
        self.send_response(200)
        content_type = "application/pdf" if target.suffix == ".pdf" else "application/json"
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


with socketserver.TCPServer(("127.0.0.1", PORT), Handler) as server:
    print(f"serving {FILE} on http://127.0.0.1:{PORT}/scheme.pdf", flush=True)
    server.serve_forever()
