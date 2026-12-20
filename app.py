#!/usr/bin/env python3
"""Tanta Tools inventory API. Standard library only."""

import argparse
import json
import os
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from store import Store

LOCK = threading.Lock()


def clean(data, partial=False):
    """Check the fields we accept. Returns (cleaned, error)."""
    if not isinstance(data, dict):
        return None, "body must be a JSON object"
    out = {}
    for field in ("name", "category", "sku"):
        if field in data:
            value = data[field]
            if not isinstance(value, str) or not value.strip():
                return None, f"{field} must be a non-empty string"
            out[field] = value.strip()
        elif not partial:
            return None, f"{field} is required"
    if "price" in data:
        value = data["price"]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None, "price must be a number"
        if value < 0:
            return None, "price cannot be negative"
        out["price"] = round(float(value), 2)
    elif not partial:
        return None, "price is required"
    for field in ("stock", "reorder_level"):
        if field in data:
            value = data[field]
            if isinstance(value, bool) or not isinstance(value, int):
                return None, f"{field} must be a whole number"
            if value < 0:
                return None, f"{field} cannot be negative"
            out[field] = value
        elif field == "stock" and not partial:
            return None, "stock is required"
    unknown = set(data) - {"name", "category", "sku", "price", "stock", "reorder_level"}
    if unknown:
        return None, "unknown field: " + ", ".join(sorted(unknown))
    if partial and not out:
        return None, "nothing to update"
    return out, None


def make_handler(store):
    class Handler(BaseHTTPRequestHandler):
        server_version = "TantaTools/1.0"

        def log_message(self, fmt, *args):
            print(f"{self.command} {self.path} -> {args[1] if len(args) > 1 else ''}", flush=True)

        def send_json(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def read_json(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length == 0:
                return None, "empty body"
            if length > 64_000:
                return None, "body too large"
            try:
                return json.loads(self.rfile.read(length)), None
            except (ValueError, UnicodeDecodeError):
                return None, "body is not valid JSON"

        def item_id(self, path):
            parts = path.strip("/").split("/")
            if len(parts) == 2 and parts[0] == "items" and parts[1].isdigit():
                return int(parts[1])
            return None

        def do_GET(self):
            parsed = urlparse(self.path)
            query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            with LOCK:
                if parsed.path == "/health":
                    return self.send_json(200, {"status": "ok"})
                if parsed.path == "/stats":
                    return self.send_json(200, store.stats())
                if parsed.path == "/items":
                    try:
                        limit = min(max(int(query.get("limit", 50)), 1), 200)
                        offset = max(int(query.get("offset", 0)), 0)
                    except ValueError:
                        return self.send_json(400, {"error": "limit and offset must be numbers"})
                    items, total = store.list_items(
                        search=query.get("search", ""),
                        category=query.get("category", ""),
                        sort=query.get("sort", "name"),
                        limit=limit,
                        offset=offset,
                    )
                    return self.send_json(
                        200, {"items": items, "total": total, "limit": limit, "offset": offset}
                    )
                item_id = self.item_id(parsed.path)
                if item_id is not None:
                    item = store.get(item_id)
                    if item is None:
                        return self.send_json(404, {"error": "item not found"})
                    return self.send_json(200, item)
            return self.send_json(404, {"error": "route not found"})

        def do_POST(self):
            if urlparse(self.path).path != "/items":
                return self.send_json(404, {"error": "route not found"})
            data, error = self.read_json()
            if error:
                return self.send_json(400, {"error": error})
            cleaned, error = clean(data)
            if error:
                return self.send_json(400, {"error": error})
            with LOCK:
                try:
                    item = store.create(cleaned)
                except sqlite3.IntegrityError:
                    return self.send_json(409, {"error": "sku already exists"})
            return self.send_json(201, item)

        def do_PUT(self):
            item_id = self.item_id(urlparse(self.path).path)
            if item_id is None:
                return self.send_json(404, {"error": "route not found"})
            data, error = self.read_json()
            if error:
                return self.send_json(400, {"error": error})
            cleaned, error = clean(data, partial=True)
            if error:
                return self.send_json(400, {"error": error})
            with LOCK:
                try:
                    item = store.update(item_id, cleaned)
                except sqlite3.IntegrityError:
                    return self.send_json(409, {"error": "sku already exists"})
            if item is None:
                return self.send_json(404, {"error": "item not found"})
            return self.send_json(200, item)

        def do_DELETE(self):
            item_id = self.item_id(urlparse(self.path).path)
            if item_id is None:
                return self.send_json(404, {"error": "route not found"})
            with LOCK:
                deleted = store.delete(item_id)
            if not deleted:
                return self.send_json(404, {"error": "item not found"})
            return self.send_json(200, {"deleted": item_id})

    return Handler


def serve(host, port, db_path, seed=True):
    store = Store(db_path)
    if seed:
        added = store.seed_if_empty()
        if added:
            print(f"Seeded {added} items into {db_path}", flush=True)
    server = ThreadingHTTPServer((host, port), make_handler(store))
    print(f"Tanta Tools API on http://{host}:{server.server_address[1]}  (db: {db_path})", flush=True)
    return server, store


def main():
    parser = argparse.ArgumentParser(description="Tanta Tools inventory API")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--db", default=os.path.join(os.path.dirname(__file__), "inventory.db"))
    parser.add_argument("--no-seed", action="store_true", help="do not add the sample items")
    args = parser.parse_args()
    server, store = serve(args.host, args.port, args.db, seed=not args.no_seed)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
        store.close()


if __name__ == "__main__":
    main()
