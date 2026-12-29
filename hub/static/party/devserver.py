#!/usr/bin/env python3
"""Local test server for party games: python3 devserver.py [port], then open /games/party-dev. Localhost only."""
import http.server, os, sys
from urllib.parse import urlsplit
ROOT = os.path.dirname(os.path.abspath(__file__))
PAGES = {"/games/party": "host.html", "/games/join": "join.html", "/games/party-dev": "dev.html"}
class H(http.server.SimpleHTTPRequestHandler):
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map, ".js": "text/javascript", ".mjs": "text/javascript"}
    def __init__(self, *a, **k): super().__init__(*a, directory=ROOT, **k)
    def do_GET(self):
        p = urlsplit(self.path).path
        if p in PAGES: self.path = "/" + PAGES[p]
        elif p.startswith("/games/party-assets/"): self.path = p[len("/games/party-assets"):]
        else: return self.send_error(404)
        super().do_GET()
    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-src 'self'")
        super().end_headers()
    def log_message(self, *a): pass
if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8123
    http.server.ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
