#!/usr/bin/env python3
"""Small read-only same-origin quote proxy and static file server; no dependencies."""
import argparse
import http.client
import json
import math
import mimetypes
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

QUOTES_URL = "https://api.miletrades.site/api/v1/quotes"
UPSTREAM_TIMEOUT = 5  # seconds per socket operation, not a total wall-clock deadline
MAX_UPSTREAM_BYTES = 512 * 1024
MAX_QUOTES = 1000
MAX_TEXT = 200
MAX_STATIC_BYTES = 4 * 1024 * 1024
ASSET_CLASSES = {"synthetic", "forex", "crypto", "indices", "commodities"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def load_quotes():
    request = Request(QUOTES_URL, headers={"Accept": "application/json", "User-Agent": "Futubiz-Practice/1.0"})
    with build_opener(NoRedirect()).open(request, timeout=UPSTREAM_TIMEOUT) as response:
        if response.status != 200:
            raise ValueError("unexpected upstream status")
        declared = response.headers.get("Content-Length")
        if declared is not None:
            try:
                if int(declared) < 0 or int(declared) > MAX_UPSTREAM_BYTES:
                    raise ValueError("upstream body too large")
            except ValueError as exc:
                raise ValueError("invalid or oversized upstream body") from exc
        raw = response.read(MAX_UPSTREAM_BYTES + 1)
    if len(raw) > MAX_UPSTREAM_BYTES:
        raise ValueError("upstream body too large")
    data = json.loads(raw.decode("utf-8"), parse_constant=lambda _: (_ for _ in ()).throw(ValueError("invalid number")))
    if not isinstance(data, dict) or not isinstance(data.get("quotes"), list) or len(data["quotes"]) > MAX_QUOTES:
        raise ValueError("invalid upstream shape")
    result = []
    for row in data["quotes"]:
        if not isinstance(row, dict):
            raise ValueError("invalid quote")
        symbol, label, category = row.get("symbol"), row.get("label"), row.get("asset_class")
        price, precision = row.get("price"), row.get("precision")
        if (not isinstance(symbol, str) or not symbol or len(symbol) > MAX_TEXT or
                not isinstance(label, str) or not label or len(label) > MAX_TEXT or
                category not in ASSET_CLASSES or isinstance(price, bool) or
                not isinstance(price, (int, float)) or not math.isfinite(price) or price < 0 or
                isinstance(precision, bool) or not isinstance(precision, int) or not 0 <= precision <= 18):
            raise ValueError("invalid quote fields")
        result.append({"symbol": symbol, "label": label, "asset_class": category,
                       "price": price, "precision": precision})
    return result


class Handler(BaseHTTPRequestHandler):
    server_version = "FutubizPractice"
    sys_version = ""

    def headers_for(self, status, content_type, length):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()

    def json_response(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.headers_for(status, "application/json; charset=utf-8", len(body))
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlsplit(self.path)
        if parsed.path == "/api/quotes":
            if parsed.query:
                self.json_response(400, {"error": "Query parameters are not supported"})
                return
            try:
                quotes = load_quotes()
            except (TimeoutError, socket.timeout):
                self.json_response(504, {"error": "Quote provider timed out"})
                return
            except HTTPError as exc:
                exc.close()
                self.json_response(502, {"error": "Quote provider unavailable"})
                return
            except URLError as exc:
                if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                    self.json_response(504, {"error": "Quote provider timed out"})
                else:
                    self.json_response(502, {"error": "Quote provider unavailable"})
                return
            except (ValueError, TypeError, OverflowError, UnicodeError, OSError, http.client.HTTPException):
                self.json_response(502, {"error": "Invalid or unavailable quote data"})
                return
            self.json_response(200, {"source": "Mile public quotes", "quotes": quotes})
            return
        if parsed.path.startswith("/api/"):
            self.json_response(404, {"error": "Not found"})
            return
        self.serve_static(parsed.path)

    def serve_static(self, raw_path):
        decoded = unquote(raw_path)
        parts = decoded.split("/")
        if any(p in ("..", ".") or p.startswith(".") or "\\" in p or "\x00" in p for p in parts if p):
            self.json_response(404, {"error": "Not found"})
            return
        relative = decoded.lstrip("/") or "index.html"
        root = self.server.static_dir.resolve()
        try:
            file = (root / relative).resolve()
            if not file.is_relative_to(root) or not file.is_file() or file.stat().st_size > MAX_STATIC_BYTES:
                raise ValueError("not a permitted file")
            body = file.read_bytes()
            if len(body) > MAX_STATIC_BYTES:
                raise ValueError("file too large")
        except (OSError, ValueError):
            self.json_response(404, {"error": "Not found"})
            return
        content_type = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        self.headers_for(200, content_type, len(body))
        self.wfile.write(body)

    def method_not_allowed(self):
        self.send_response(405)
        self.send_header("Allow", "GET")
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = method_not_allowed


def make_server(host, port, static_dir):
    server = ThreadingHTTPServer((host, port), Handler)
    server.static_dir = Path(static_dir)
    return server


def main():
    parser = argparse.ArgumentParser(description="Futubiz read-only development server")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--static-dir", default=str(Path(__file__).parent / "public"))
    args = parser.parse_args()
    if not Path(args.static_dir).is_dir():
        parser.error("static directory does not exist")
    server = make_server(args.host, args.port, args.static_dir)
    print(f"Listening on http://{args.host}:{server.server_port} (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
