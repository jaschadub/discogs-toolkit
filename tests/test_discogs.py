"""End-to-end tests: the real command line against a simulated Discogs API."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SCRIPT = Path(__file__).parent.parent / "skills/discogs-collection/scripts/discogs.py"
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
        self.log = []
        self.has_seller_settings = True
        self.extra_count = 0
        self.nothing_for_sale = False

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
            return 200, {NM: {"currency": "USD", "value": 50.0},
                         VGP: {"currency": "USD", "value": 20.0}}
        if parts[:2] == ["marketplace", "stats"]:
            if self.nothing_for_sale:
                return 200, {"lowest_price": None, "num_for_sale": None}
            return 200, {"lowest_price": {"currency": query.get("curr_abbr", ["USD"])[0],
                                          "value": 5.0}, "num_for_sale": 3}
        assert parts[:2] == ["users", "tester"], path
        rest = parts[2:]
        if not rest:
            return 200, {"username": "tester", "curr_abbr": "USD"}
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

    def page(self, rows, key, query):
        size, number = 2, int(query.get("page", ["1"])[0])
        return {"pagination": {"items": len(rows) + (self.extra_count if key == "releases" else 0),
                               "pages": max(1, -(-len(rows) // size)), "page": number},
                key: rows[(number - 1) * size:number * size]}


class DiscogsTest(unittest.TestCase):
    def setUp(self):
        self.api = Discogs()
        api = self.api

        class Handler(BaseHTTPRequestHandler):
            def serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                url = urlparse(self.path)
                api.log.append((self.command, url.path, body))
                if self.headers.get("Authorization") != "Discogs token=secret":
                    status, data = 401, {"message": "You must authenticate"}
                elif api.fail_next:
                    status, data = api.fail_next.pop(0), {"message": "oops"}
                else:
                    status, data = api.handle(self.command, url.path, parse_qs(url.query), body)
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "http://127.0.0.1:1/stolen")
                raw = json.dumps(copy.deepcopy(data)).encode() if data is not None else b""
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("X-Discogs-Ratelimit-Remaining", "50")
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PUT = do_DELETE = serve

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.home = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.home.cleanup()

    extra_env = {}

    def run_cli(self, *args, ok=True, token="secret", stdin=""):
        env = {**os.environ, "DISCOGS_API": f"http://127.0.0.1:{self.server.server_port}",
               "DISCOGS_HOME": self.home.name, "XDG_CONFIG_HOME": self.home.name,
               "DISCOGS_TOKEN": token, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1",
               "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1", **self.extra_env}
        result = subprocess.run([sys.executable, str(SCRIPT), *args], env=env, input=stdin,
                                capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout + result.stderr

    def ids(self, *args):
        return self.run_cli("search", *args, "--ids").split()

    def writes(self):
        return [entry for entry in self.api.log if entry[0] != "GET"]

    def test_search_filters(self):
        self.run_cli("sync")
        self.assertEqual(self.ids("bjork"), ["12"])
        self.assertEqual(self.ids("miles", "blue"), ["11", "13"])
        self.assertEqual(self.ids("--year", "1990-"), ["12", "13"])
        self.assertEqual(self.ids("--year", "-1965"), ["11"])
        self.assertEqual(self.ids("--genre", "jazz", "--year", "1959"), ["11"])
        self.assertEqual(self.ids("--field", "media condition=near mint"), ["11"])
        self.assertEqual(len(self.ids("--field", "Media Condition=")), 4)
        self.assertEqual(self.ids("--added", "2025-01-12..2025-01-13"), ["12", "13"])
        self.assertEqual(self.ids("--wants"), ["4"])
        # LIKE wildcards in the search text are literal
        self.assertEqual(self.ids("100%"), ["14", "15"])
        self.assertEqual(self.ids("t_go"), [])
        self.assertEqual(len(self.ids()), 5)
        self.assertIn("Can  ", self.run_cli("search", "tago"))
        self.assertIn("There is:", self.run_cli("search", "--folder", "Nope", ok=False))

    def test_sync_tracks_changes(self):
        self.assertIn("baseline", self.run_cli("sync"))
        del self.api.items[12]
        self.api.items[13]["rating"] = 4
        self.api.items[20] = {**self.api.items[14], "instance_id": 20, "id": 5}
        self.assertIn("1 added, 1 removed, 1 edited", self.run_cli("sync"))
        self.assertIn("0 added, 0 removed, 0 edited", self.run_cli("sync"))
        history = json.loads(self.run_cli("history", "--json"))
        self.assertEqual({h["kind"] for h in history}, {"added", "removed", "edited"})
        self.assertIn("$1,030.00", self.run_cli("history", "--value"))

    def test_sync_with_wrong_total_still_finishes(self):
        self.api.extra_count = 1
        self.assertIn("reports 6 releases but lists 5", self.run_cli("sync"))

    def test_edits_preview_then_apply(self):
        self.run_cli("sync")
        commands = [
            ("move", "Jazz", "11"), ("rate", "5", "11"), ("set", "Media Condition", "vg+", "11"),
            ("remove", "15"), ("add", "5"), ("want", "add", "5"), ("want", "remove", "4"),
            ("folder", "create", "Rock"), ("folder", "rename", "Jazz", "Cool")]
        for command in commands:
            self.assertIn("Nothing changed", self.run_cli(*command))
        self.assertEqual(self.writes(), [])
        for command in commands:
            self.run_cli(*command, "--yes")
        item = self.api.items[11]
        self.assertEqual((item["folder_id"], item["rating"]), (7, 5))
        self.assertEqual(item["notes"], [{"field_id": 1, "value": VGP}])
        self.assertNotIn(15, self.api.items)
        self.assertEqual(self.api.items[99]["id"], 5)
        self.assertEqual(list(self.api.wants), [5])
        self.assertEqual(self.api.folders[7], "Cool")
        # The local copy already matches, so a sync finds nothing new.
        self.assertIn("0 added, 0 removed, 0 edited", self.run_cli("sync"))
        self.run_cli("rate", "0", "11", "--yes")
        self.assertEqual(self.api.items[11]["rating"], 0)

    def backups(self):
        return sorted((Path(self.home.name) / "backups").glob("*"))

    def state(self):
        """Everything a restore should bring back, ignoring instance ids and dates."""
        return (sorted((i["id"], self.api.folders[i["folder_id"]], i["rating"],
                        sorted((n["field_id"], n["value"]) for n in i["notes"]))
                       for i in self.api.items.values()),
                sorted(self.api.folders.values()),
                sorted((w["id"], w.get("notes") or "") for w in self.api.wants.values()))

    def test_every_edit_makes_a_backup_first(self):
        self.run_cli("sync")
        self.run_cli("rate", "5", "11")
        self.assertEqual(self.backups(), [])
        commands = [
            ("move", "Jazz", "11"), ("rate", "5", "11"), ("rate", "0", "11"),
            ("set", "Notes", "x", "11"), ("remove", "15"), ("add", "5"), ("want", "add", "5"),
            ("want", "remove", "4"), ("folder", "create", "A"), ("folder", "rename", "A", "B"),
            ("folder", "delete", "B")]
        for count, command in enumerate(commands, 1):
            before = self.api.log[:]
            self.run_cli(*command, "--yes")
            self.assertEqual(len(self.backups()), count, command)
            new = self.api.log[len(before):]
            first_write = next(i for i, entry in enumerate(new) if entry[0] != "GET")
            self.assertTrue(any(e[1].endswith("/wants") for e in new[:first_write]), command)
        self.assertIn("folder delete", self.run_cli("backup", "--list"))

    def test_no_backup_means_no_change(self):
        self.run_cli("sync")
        (Path(self.home.name) / "backups").write_text("in the way")
        self.assertIn("nothing was changed", self.run_cli("rate", "5", "11", "--yes", ok=False))
        self.assertEqual(self.writes(), [])

    def test_backup_folder_can_be_chosen(self):
        self.run_cli("sync")
        chosen = Path(self.home.name) / "my drive"
        self.run_cli("backup", "--folder", str(chosen))
        self.run_cli("rate", "5", "11", "--yes")
        files = sorted(chosen.glob("*.json.gz"))
        self.assertEqual((len(files), self.backups()), (2, []))
        # A folder that has gone missing blocks the edit and is not silently recreated.
        chosen.rename(Path(self.home.name) / "unplugged")
        writes = len(self.writes())
        self.assertIn("not available", self.run_cli("rate", "4", "11", "--yes", ok=False))
        self.assertEqual((len(self.writes()), chosen.exists()), (writes, False))
        elsewhere = Path(self.home.name) / "unplugged" / files[0].name
        self.assertIn("rating 5 -> 0", self.run_cli("restore", str(elsewhere)))

    def test_working_copy_is_saved_back(self):
        self.extra_env = {"DISCOGS_WORKING_COPY": "1"}
        self.run_cli("sync")
        self.run_cli("rate", "5", "11", "--yes")
        # An edit that fails partway still records the ones that were done.
        del self.api.items[13]
        self.run_cli("rate", "4", "12", "13", "--yes", ok=False)
        self.extra_env = {}
        self.assertEqual(self.ids("--rating", "4-5"), ["12", "11"])
        self.assertEqual(sorted(p.name for p in Path(self.home.name).iterdir()),
                         ["backups", "collection.db"])

    def test_restore(self):
        self.api.items[15].update(rating=3, folder_id=7, notes=[{"field_id": 3, "value": "scuffed"}])
        self.api.wants[4]["notes"] = "cheap copy"
        self.run_cli("sync")
        original = self.state()
        self.run_cli("backup")
        name = self.backups()[0].name
        for command in (
                ("remove", "15"), ("move", "Jazz", "11"), ("rate", "2", "12"),
                ("set", "Notes", "new", "12"), ("set", "Media Condition", "", "11"),
                ("move", "Uncategorized", "11"), ("folder", "delete", "Jazz"),
                ("want", "remove", "4")):
            self.run_cli(*command, "--yes")
        self.assertNotEqual(self.state(), original)
        writes = len(self.writes())
        self.assertIn("Nothing changed", self.run_cli("restore", name))
        self.assertEqual(len(self.writes()), writes)
        self.run_cli("restore", name, "--yes")
        self.assertEqual(self.state(), original)
        # A second restore finds the re-added copy instead of adding it again.
        self.assertIn("already matches", self.run_cli("restore", name))

    def test_restore_one_item(self):
        self.run_cli("sync")
        self.run_cli("rate", "5", "11", "12", "--yes")
        name = self.backups()[0].name
        self.run_cli("restore", name, "11", "--yes")
        self.assertEqual([self.api.items[i]["rating"] for i in (11, 12)], [0, 5])
        self.assertIn("Not in that backup", self.run_cli("restore", name, "77", ok=False))

    def test_edit_refuses_stale_copy(self):
        self.run_cli("sync")
        self.api.items[11]["notes"].append({"field_id": 3, "value": "written on the site"})
        self.assertIn("was edited on Discogs", self.run_cli("set", "Notes", "x", "11", "--yes", ok=False))
        self.assertEqual(self.writes(), [])

    def test_bulk_edit_and_limits(self):
        self.run_cli("sync")
        ids = self.run_cli("search", "--genre", "jazz", "--ids")
        self.run_cli("move", "Jazz", "-", "--yes", stdin=ids)
        self.assertEqual([self.api.items[i]["folder_id"] for i in (11, 13)], [7, 7])
        self.assertIn("over the limit", self.run_cli("remove", "11", "12", "--max", "1", ok=False))
        self.assertIn("holds 2 items", self.run_cli("folder", "delete", "Jazz", ok=False))
        self.assertIn("must be one of", self.run_cli("set", "Media Condition", "bad", "11", ok=False))
        self.assertIn("No copy", self.run_cli("rate", "5", "1", ok=False))

    def test_analysis(self):
        self.run_cli("sync")
        stats = json.loads(self.run_cli("stats", "--by", "decade", "--by", "genre", "--json"))
        self.assertEqual(stats["items"], 5)
        decades = {g["name"]: g["items"] for g in stats["groups"]["decade"]}
        self.assertEqual(decades, {"1950s": 1, "1970s": 2, "1990s": 2})
        self.run_cli("stats")
        reports = {r["report"]: r["items"] for r in json.loads(self.run_cli("check", "--json"))}
        self.assertEqual(reports, {"duplicates": 2, "versions": 2, "ungraded": 5, "unrated": 5,
                                   "uncategorized": 5, "wanted": 2})
        self.run_cli("check", "duplicates")

    def test_prices_and_value(self):
        self.run_cli("sync")
        self.assertIn("1 still to fetch", self.run_cli("prices", "--limit", "3"))
        self.assertIn("0 still to fetch", self.run_cli("prices"))
        value = json.loads(self.run_cli("value", "--json"))
        self.assertEqual(value["totals"], {"USD": 130.0})  # one NM at 50, four assumed VG+ at 20
        self.assertEqual(value["items"][0]["instance_id"], 11)

    def test_prices_without_seller_settings(self):
        self.api.has_seller_settings = False
        self.run_cli("sync")
        self.assertIn("seller settings", self.run_cli("prices"))
        self.assertEqual(json.loads(self.run_cli("value", "--json"))["totals"], {"USD": 25.0})

    def deals(self, *args):
        return json.loads(self.run_cli("deal", *args, "--json"))

    def test_deal_uses_suggestion_for_the_grade(self):
        self.run_cli("sync")
        rows = self.deals("1:20", "1:20:NM", "3:22", "4:26", "5:100:nm")
        self.assertEqual([r["verdict"] for r in rows],
                         ["fair price", "good price", "fair price", "a bit high", "overpriced"])
        self.assertIn("assumed", rows[0]["basis"])
        self.assertEqual([r["status"] for r in rows],
                         ["own 1, own another version"] * 2
                         + ["own 1, own another version", "own 2, on wantlist", "not owned"])
        self.assertIn("GOOD PRICE: asking 20.00 USD, 40% of the", self.run_cli("deal", "1:20:NM"))

    def test_deal_without_suggestions(self):
        self.api.has_seller_settings = False
        self.assertEqual(self.deals("1:4")[0]["status"], "not checked, run sync")
        rows = self.deals("1:4", "1:7", "1:10", "1:20")
        self.assertEqual([r["verdict"] for r in rows],
                         ["good price", "probably fair if clean", "unclear, check past sales",
                          "looks high"])
        self.assertIn("may be a worn copy", self.run_cli("deal", "1:4"))
        self.api.nothing_for_sale = True
        self.assertEqual(self.deals("1:4")[0]["verdict"], "no price data")

    def test_deal_never_mixes_currencies(self):
        # Suggestions come in USD here, so a price in EUR is held against EUR listings only.
        row = self.deals("1:4", "--currency", "eur")[0]
        self.assertEqual((row["suggested"], row["lowest"], row["currency"]), (None, 5.0, "EUR"))

    def test_deal_rejects_bad_input(self):
        for offer in ("1", "1:x", "1:-5", "x:5", "1:nan", "1:5:great"):
            self.run_cli("deal", offer, ok=False)

    def test_add_with_grades(self):
        self.run_cli("sync")
        command = ("add", "5", "--folder", "Jazz", "--media", "vg+", "--sleeve", "NM",
                   "--notes", "Paid $8")
        self.assertIn("Media Condition 'Very Good Plus (VG+)'", self.run_cli(*command))
        self.assertEqual(self.writes(), [])
        self.run_cli(*command, "--yes")
        self.assertEqual(self.api.items[99]["folder_id"], 7)
        self.assertEqual({n["field_id"]: n["value"] for n in self.api.items[99]["notes"]},
                         {1: VGP, 2: NM, 3: "Paid $8"})
        self.assertIn("0 added, 0 removed, 0 edited", self.run_cli("sync"))
        self.assertIn("must be one of", self.run_cli("add", "5", "--media", "bad", ok=False))

    def test_sql_is_read_only(self):
        self.run_cli("sync")
        self.assertIn("5", self.run_cli("sql", "SELECT COUNT(*) AS n FROM collection"))
        for query in ("DELETE FROM items", "ATTACH '/tmp/x.db' AS x", "DROP TABLE items",
                      "PRAGMA user_version = 3"):
            self.assertIn("Query failed", self.run_cli("sql", query, ok=False))
        self.assertEqual(len(self.ids()), 5)

    def test_find_marks_owned(self):
        self.run_cli("sync")
        del self.api.items[13]
        self.run_cli("sync")
        hits = json.loads(self.run_cli("find", "x", "--json"))
        self.assertEqual({h["id"]: h["status"] for h in hits},
                         {1: "own", 2: "own", 3: "own another version", 4: "own", 5: ""})

    def test_show_and_export(self):
        self.run_cli("sync")
        self.assertIn("In collection: copy 11", self.run_cli("show", "1"))
        target = Path(self.home.name) / "out.csv"
        self.run_cli("export", str(target))
        self.assertEqual(len(target.read_text(encoding="utf-8").splitlines()), 6)
        self.assertIn("--force", self.run_cli("export", str(target), ok=False))

    def test_errors(self):
        self.assertIn("No Discogs token", self.run_cli("sync", token="", ok=False))
        self.assertIn("token is valid", self.run_cli("sync", token="bad", ok=False))
        self.assertIn("Run 'sync' first", self.run_cli("search", "x", ok=False))
        self.api.fail_next = [500]
        self.run_cli("sync")
        # Writes are never repeated after a server error, and redirects are not followed.
        self.api.log.clear()
        original = self.api.handle

        def handle(method, *rest):
            return (500, {"message": "oops"}) if method != "GET" else original(method, *rest)

        self.api.handle = handle
        self.run_cli("rate", "3", "11", "--yes", ok=False)
        self.assertEqual(len(self.writes()), 1)
        self.api.fail_next = [302]
        self.assertIn("302", self.run_cli("sync", ok=False))


if __name__ == "__main__":
    unittest.main()
