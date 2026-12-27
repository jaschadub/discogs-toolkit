"""A simulated Discogs API, and the base class for tests that run the command line against it."""
import copy
import csv
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SCRIPTS = Path(__file__).parent.parent / "skills/discogs-toolkit/scripts"
NM, VGP = "Near Mint (NM or M-)", "Very Good Plus (VG+)"


def info(release_id, artist, title, year, genre, master=0, fmt="Vinyl"):
    return {
        "id": release_id, "master_id": master, "title": title, "year": year, "thumb": "",
        "artists": [{"name": artist, "anv": "", "join": ""}],
        "labels": [{"name": "Label", "catno": f"CAT {release_id}"}],
        "formats": [{"name": fmt, "qty": "1", "descriptions": ["LP", "Album"]}],
        "genres": [genre], "styles": ["Modal"] if genre == "Jazz" else [],
    }


class Discogs:
    def __init__(self):
        self.releases = {r["id"]: r for r in (
            info(1, "Miles Davis", "Kind Of Blue", 1959, "Jazz", 100),
            info(2, "Björk", "Debut", 1993, "Electronic", 200, "CD"),
            info(3, "Miles Davis", "Kind Of Blue", 1997, "Jazz", 100),
            info(4, "Can (2)", "100% Tago_Mago", 1971, "Rock", 300),
            info(5, "New Artist", "New Album", 2020, "Rock"))}
        self.folders = {0: "All", 1: "Uncategorized", 7: "Jazz"}
        self.items = {}
        for instance, release in ((11, 1), (12, 2), (13, 3), (14, 4), (15, 4)):
            self.items[instance] = {
                "id": release, "instance_id": instance, "folder_id": 1, "rating": 0,
                "date_added": f"2025-01-{instance}T00:00:00-08:00", "notes": []}
        self.items[11]["notes"] = [{"field_id": 1, "value": NM}]
        self.wants = {4: {"id": 4, "rating": 0, "notes": ""}}
        self.fail_next = []
        self.times = []
        self.retry_after = None
        self.log = []
        self.has_seller_settings = True
        self.extra_count = 0
        self.nothing_for_sale = False
        self.currency = "USD"
        self.unverified = False  # a new seller, whose published listings stay Pending
        self.listings = {}
        self.orders = {}
        self.uploads = []
        self.upload_side_effect = None
        self.upload_finishes = True
        self.entries = []
        self.messages = []

    def full(self, item):
        return {**item, "basic_information": self.releases[item["id"]]}

    def handle(self, method, path, query, body):
        parts = path.strip("/").split("/")
        if path == "/oauth/identity":
            return 200, {"username": "tester"}
        if path == "/database/search":
            hits = [{"id": r["id"], "type": "release", "master_id": r["master_id"],
                     "title": r["title"], "format": ["Vinyl"], "label": ["Label"]}
                    for r in self.releases.values()]
            return 200, {"results": hits, "pagination": {"items": len(hits), "pages": 1}}
        if parts[0] == "releases" and len(parts) == 2:
            release = self.releases.get(int(parts[1]))
            return (200, release) if release else (404, {"message": "Release not found."})
        if parts[0] == "releases" and method == "DELETE":
            for item in self.items.values():
                if item["id"] == int(parts[1]):
                    item["rating"] = 0
            return 204, None
        if parts[:2] == ["marketplace", "price_suggestions"]:
            if not self.has_seller_settings:
                return 404, {"message": "You must fill out your seller settings first."}
            return 200, {NM: {"currency": self.currency, "value": 50.0},
                         VGP: {"currency": self.currency, "value": 20.0}}
        if parts[:2] == ["marketplace", "stats"]:
            if self.nothing_for_sale:
                return 200, {"lowest_price": None, "num_for_sale": None}
            return 200, {"lowest_price": {"currency": query.get("curr_abbr", ["USD"])[0],
                                          "value": 5.0}, "num_for_sale": 3}
        if parts[:2] == ["marketplace", "fee"]:
            assert "." in parts[2], "Discogs answers 404 to a price without decimals"
            return 200, {"value": round(float(parts[2]) * 0.09, 2), "currency": parts[3]}
        if parts[0] == "inventory":
            return self.inventory_file(method, parts[1:], body)
        if parts[:2] == ["marketplace", "orders"]:
            return self.order(method, parts[2:], query, body)
        if parts[0] in ("artists", "labels"):
            source = {"id": int(parts[1]), "name": "Miles Davis"}
            return 200, self.page(self.entries, "releases", query) if parts[2:] else source
        if parts[0] == "masters":
            versions = [r for r in self.releases.values() if r["master_id"] == int(parts[1])]
            if not parts[2:]:
                return 200, {"title": versions[0]["title"], "artists": versions[0]["artists"],
                             "year": 1959}
            return 200, self.page([{"id": r["id"], "released": str(r["year"]), "country": "US"}
                                   for r in versions], "versions", query)
        if parts[:2] == ["marketplace", "listings"]:
            return self.listing(method, parts[2:], body)
        assert parts[:2] == ["users", "tester"], path
        rest = parts[2:]
        if not rest:
            return 200, {"username": "tester", "curr_abbr": "USD"}
        if rest[0] == "inventory":
            rows = [x for x in self.listings.values() if x["status"] == query["status"][0]]
            return 200, self.page(rows, "listings", query)
        if rest[0] == "wants":
            if len(rest) == 1:
                rows = [self.full(w) for w in self.wants.values()]
                return 200, self.page(rows, "wants", query)
            if method == "DELETE":
                del self.wants[int(rest[1])]
                return 204, None
            assert method == ("POST" if int(rest[1]) in self.wants else "PUT"), method
            self.wants[int(rest[1])] = {"id": int(rest[1]), **(body or {})}
            return 201, {}
        assert rest[0] == "collection"
        rest = rest[1:]
        if rest == ["value"]:
            return 200, {"minimum": "$10.00", "median": "$20.00", "maximum": "$1,030.00"}
        if rest == ["fields"]:
            return 200, {"fields": [
                {"id": 1, "name": "Media Condition", "type": "dropdown", "options": [NM, VGP]},
                {"id": 2, "name": "Sleeve Condition", "type": "dropdown", "options": [NM, VGP]},
                {"id": 3, "name": "Notes", "type": "textarea", "lines": 3}]}
        if rest[0] == "releases":
            rows = [self.full(i) for i in self.items.values() if i["id"] == int(rest[1])]
            return 200, self.page(rows, "releases", query)
        assert rest[0] == "folders"
        if len(rest) == 1:
            if method == "POST":
                new = max(self.folders) + 1
                self.folders[new] = body["name"]
                return 201, {"id": new, "name": body["name"], "count": 0}
            return 200, {"folders": [{"id": k, "name": v} for k, v in self.folders.items()]}
        folder = int(rest[1])
        if len(rest) == 2:
            if method == "DELETE":
                del self.folders[folder]
                return 204, None
            self.folders[folder] = body["name"]
            return 200, {}
        if len(rest) == 3:
            return 200, self.page([self.full(i) for i in self.items.values()], "releases", query)
        if len(rest) == 4:
            assert folder != 0
            new = max(99, *(i + 1 for i in self.items))
            self.items[new] = {"id": int(rest[3]), "instance_id": new, "folder_id": folder,
                               "rating": 0, "date_added": "2026-01-01T00:00:00-08:00", "notes": []}
            return 201, {"instance_id": new, "resource_url": ""}
        item = self.items.get(int(rest[5]))
        if not item or item["folder_id"] != folder or item["id"] != int(rest[3]):
            return 404, {"message": "not found"}
        if method == "DELETE":
            del self.items[int(rest[5])]
        elif len(rest) == 8:
            item["notes"] = [n for n in item["notes"] if n["field_id"] != int(rest[7])]
            if body["value"]:
                item["notes"].append({"field_id": int(rest[7]), "value": body["value"]})
        else:
            item.update(body)
        return 204, None

    def inventory_file(self, method, rest, body):
        job = {"id": 9, "status": "success", "finished_ts": "2026-12-27", "created_ts": "2026-12-27",
               "results": f"{len(self.uploads)} files"}
        if method == "GET":
            if rest[2:] == ["download"]:
                return 200, b"listing_id,comments\r\n501,\"two\r\nlines\"\r\n"
            if not self.upload_finishes:
                job.update(finished_ts=None, status="pending")
            return 200, job if rest[1:] else {"items": [job]}
        if rest[0] == "upload":
            rows = list(csv.DictReader(io.StringIO(body)))
            self.uploads.append((rest[1], rows))
            for row in rows:
                if rest[1] == "delete":
                    del self.listings[int(row["listing_id"])]
                    continue
                fields = {
                    "price": float(row["price"]), "condition": row["media_condition"],
                    "sleeve_condition": row["sleeve_condition"] or None, "status": "For Sale",
                    "comments": row["comments"], "allow_offers": row["accept_offer"] == "Y",
                    "location": row["location"], "external_id": row["external_id"]}
                if rest[1] == "add":
                    self.listing("POST", [], {"release_id": int(row["release_id"]), **fields})
                else:
                    fields["price"] = {"value": fields["price"], "currency": self.currency}
                    self.listings[int(row["listing_id"])].update(fields)
            if self.upload_side_effect:
                self.upload_side_effect()
        return 200, {"Location": f"https://api.discogs.com/inventory/{rest[0]}/9"}

    def order(self, method, rest, query, body):
        if not rest:
            status = query.get("status", [None])[0]
            rows = [o for o in self.orders.values() if status in (None, o["status"])]
            return 200, self.page(rows, "orders", query)
        order = self.orders.get(rest[0])
        if not order:
            return 404, {"message": "The requested order was not found."}
        if method == "GET":
            return 200, self.page(self.messages, "messages", query) if rest[1:] else order
        if "status" in body:
            assert body["status"] in order["next_status"] and "shipping" not in body
            order["status"] = body["status"]
        if "shipping" in body:
            order["shipping"]["value"], order["status"] = body["shipping"], "Invoice Sent"
        order.update({k: v for k, v in body.items() if k == "tracking"})
        if "message" in body:
            assert rest[1:] == ["messages"]
            self.messages.insert(0, {"message": body["message"], "timestamp": "2026-12-27T10:00",
                                     "from": {"username": "tester"}, "type": "message"})
        return 200, order

    def listing(self, method, rest, body):
        if not rest:
            assert method == "POST" and {"release_id", "condition", "price", "status"} <= set(body)
            new = max(self.listings, default=500) + 1
            self.listings[new] = {
                "quantity": 1, "allow_offers": False, "comments": "", "location": "",
                "external_id": "", "sleeve_condition": None, "weight": 230, "format_quantity": 1,
                **{k: v for k, v in body.items() if k != "release_id"}, "id": new,
                "price": {"value": body["price"], "currency": self.currency},
                "posted": "2026-12-01T00:00:00-08:00",
                "release": {"id": body["release_id"],
                            "description": self.releases[body["release_id"]]["title"]}}
            return 201, {"listing_id": new, "resource_url": ""}
        listing = self.listings.get(int(rest[0]))
        if not listing:
            return 404, {"message": "The requested resource was not found."}
        if method == "GET":
            return 200, listing
        if method == "DELETE":
            del self.listings[int(rest[0])]
            return 204, None
        if listing["status"] not in ("For Sale", "Draft", "Expired"):
            return 403, {"message": "This listing cannot be modified"}
        listing["quantity"] = 1  # what Discogs can do when an edit leaves it out
        listing.update(body)
        if self.unverified and listing["status"] == "For Sale":
            listing["status"] = "Pending"
        if "price" in body:
            listing["price"] = {"value": body["price"], "currency": self.currency}
            listing["posted"] = "reset"
        return 204, None

    def page(self, rows, key, query):
        size, number = 2, int(query.get("page", ["1"])[0])
        return {"pagination": {"items": len(rows) + (self.extra_count if key == "releases" else 0),
                               "pages": max(1, -(-len(rows) // size)), "page": number},
                key: rows[(number - 1) * size:number * size]}


class SimulatorTest(unittest.TestCase):
    script = "discogs.py"

    def setUp(self):
        self.api = Discogs()
        api = self.api

        class Handler(BaseHTTPRequestHandler):
            def serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else None
                if body and "multipart" in self.headers["Content-Type"]:
                    body = body.decode().split("\r\n\r\n", 1)[1].rsplit("\r\n--", 1)[0]
                elif body:
                    body = json.loads(body)
                url = urlparse(self.path)
                api.log.append((self.command, url.path, body))
                api.times.append(time.time())
                if self.headers.get("Authorization") != "Discogs token=secret":
                    status, data = 401, {"message": "You must authenticate"}
                elif api.fail_next:
                    status, data = api.fail_next.pop(0), {"message": "oops"}
                else:
                    status, data = api.handle(self.command, url.path, parse_qs(url.query), body)
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "http://127.0.0.1:1/stolen")
                if isinstance(data, dict) and "Location" in data:
                    self.send_header("Location", data["Location"])
                raw = data if isinstance(data, bytes) else (
                    json.dumps(copy.deepcopy(data)).encode() if data is not None else b"")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("X-Discogs-Ratelimit-Remaining", "50")
                if status == 429 and api.retry_after:
                    self.send_header("Retry-After", str(api.retry_after))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PUT = do_DELETE = serve

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.home = tempfile.TemporaryDirectory()
        self.caches = tempfile.TemporaryDirectory()  # one per command, so tests never wait

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.home.cleanup()
        self.caches.cleanup()

    extra_env = {}

    def run_cli(self, *args, ok=True, token="secret", stdin="", script=None):
        env = {**os.environ, "DISCOGS_API": f"http://127.0.0.1:{self.server.server_port}",
               "DISCOGS_HOME": self.home.name, "XDG_CONFIG_HOME": self.home.name,
               "XDG_CACHE_HOME": tempfile.mkdtemp(dir=self.caches.name),
               "DISCOGS_TOKEN": token, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1",
               "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1", **self.extra_env}
        result = subprocess.run([sys.executable, str(SCRIPTS / (script or self.script)), *args], env=env, input=stdin,
                                capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout + result.stderr

    def ids(self, *args):
        return self.run_cli("search", *args, "--ids").split()

    def run_json(self, *args):
        """Run with --json, ignoring the progress messages that follow it on stderr."""
        return json.JSONDecoder().raw_decode(self.run_cli(*args, "--json"))[0]

    def writes(self):
        return [entry for entry in self.api.log if entry[0] != "GET"]

    def backups(self):
        return sorted((Path(self.home.name) / "backups").glob("*"))
