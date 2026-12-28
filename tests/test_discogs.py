"""End-to-end tests of discogs.py against a simulated Discogs API."""
import json
import sqlite3
import threading
import time
import unittest
from pathlib import Path

from simulator import NM, SCRIPTS, VGP, SimulatorTest


class DiscogsTest(SimulatorTest):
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
        for token, reason in (("", "No Discogs token"), ("bad", "did not accept the token")):
            output = self.run_cli("sync", token=token, ok=False)
            self.assertIn(reason, output)
            # The assistant repeats this, so it must hold everything the user needs.
            self.assertIn("https://www.discogs.com/settings/developers", output)
            self.assertRegex(output, r"python3? .*discogs\.py['\"]? login")
            self.assertIn(str(SCRIPTS.resolve()), output)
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

    def test_commands_share_one_request_limit(self):
        self.extra_env = {"XDG_CACHE_HOME": self.home.name}
        self.run_cli("sync")
        path, = (Path(self.home.name) / "discogs-toolkit").glob("requests-*.db")
        self.assertNotIn("secret", path.name)
        used = len(self.api.log)
        db = sqlite3.connect(path)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM sent").fetchone()[0], used)
        # 53 requests that leave the moving minute 6 seconds from now, so 2 are still free.
        free_at = time.time() + 6
        with db:
            db.execute("DELETE FROM sent")
            db.executemany("INSERT INTO sent VALUES (?)", [(free_at - 61,)] * 53)
        db.close()
        self.api.times.clear()
        output = []
        commands = [threading.Thread(target=lambda: output.append(
            self.run_cli("show", "1", "--refresh"))) for _ in range(4)]
        for command in commands:
            command.start()
        for command in commands:
            command.join()
        self.assertEqual(len(output), 4)
        self.assertEqual([at >= free_at for at in sorted(self.api.times)],
                         [False, False, True, True])
        self.assertEqual(sum("Waiting" in x for x in output), 2)

    def test_waits_as_long_as_discogs_asks(self):
        self.api.fail_next = [429]
        self.api.retry_after = 6
        started = time.time()
        self.assertIn("waiting 6s", self.run_cli("sync"))
        self.assertGreater(time.time() - started, 6)

    def test_discography(self):
        def entry(number, title, kind="master", role="Main", year=1959):
            return {"id": number, "title": title, "type": kind, "role": role, "year": year,
                    "artist": "Miles Davis"}
        self.api.entries = [
            entry(100, "Kind Of Blue"), entry(1, "Kind of  Blue", "release"),
            entry(900, "Sketches Of Spain", year=1960), entry(901, "No Year", year=0),
            entry(902, "Guest Spot", role="Appearance")]
        self.run_cli("sync")
        found = self.run_json("artist", "55")
        self.assertEqual([(x["title"], x["status"], x["entries"]) for x in found["albums"]], [
            ("Kind Of Blue", "own", 2), ("Sketches Of Spain", "", 1), ("No Year", "", 1)])
        self.assertEqual((found["own"], found["complete"]), (1, True))
        missing = self.run_json("artist", "55", "--missing", "--year", "1950-1969")
        self.assertEqual([x["id"] for x in missing["albums"]], [900])
        self.assertEqual(len(self.run_json("artist", "55", "--all-roles")["albums"]), 4)
        self.assertIn("Only the first 2 of 5", self.run_cli("label", "55", "--read", "2"))

    def test_versions(self):
        self.run_cli("sync")
        self.run_cli("remove", "13", "--yes")
        rows = self.run_json("versions", "3", "--release")
        self.assertEqual([(x["id"], x["status"]) for x in rows], [(1, "own"), (3, "")])
        self.assertIn("only version", self.run_cli("versions", "5", "--release", ok=False))

    def test_names_shared_by_several_artists(self):
        hits = [{"id": i, "type": "artist", "title": t} for i, t in (
            (8, "Can 7"), (55, "Can"), (56, "Can (2)"))]
        original = self.api.handle
        self.api.handle = lambda method, path, query, body: (
            (200, {"results": hits}) if path == "/database/search"
            else original(method, path, query, body))
        self.run_cli("sync")
        self.assertIn("1 more on Discogs share", self.run_cli("artist", "can"))
        self.assertIn("/artists/55", [x[1] for x in self.api.log])
        self.run_cli("artist", "Can (2)")
        self.assertIn("/artists/56", [x[1] for x in self.api.log])
        self.assertIn("8  Can 7", self.run_cli("artist", "Ca", ok=False))

    def test_blocked_by_a_sandbox(self):
        blocked = Path(self.home.name) / "file"
        blocked.write_text("")
        self.extra_env = {"DISCOGS_HOME": str(blocked / "data")}
        self.assertIn("sandbox", self.run_cli("status", ok=False))
        self.extra_env = {"DISCOGS_API": "http://127.0.0.1:1"}
        self.assertIn("sandbox", self.run_cli("sync", ok=False))

    def test_data_from_before_the_rename_stays_in_use(self):
        base = Path(self.home.name)
        self.extra_env = {"DISCOGS_HOME": "", "XDG_DATA_HOME": str(base / "data")}
        self.run_cli("sync")
        self.assertTrue((base / "data/discogs-toolkit/collection.db").exists())
        (base / "data/discogs-toolkit").rename(base / "data/discogs-collection")
        (base / "discogs-collection").mkdir()
        (base / "discogs-collection/token").write_text("secret")
        self.assertIn("tester", self.run_cli("status", token=""))
        self.run_cli("sync", token="")
        self.assertFalse((base / "data/discogs-toolkit").exists())


if __name__ == "__main__":
    unittest.main()
