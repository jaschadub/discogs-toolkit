"""End-to-end tests of seller.py against a simulated Discogs API."""
import gzip
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from simulator import NM, VGP, SimulatorTest


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


class SellerTest(SimulatorTest):
    script = "seller.py"

    def sell(self, release_id, price, condition=VGP, status="For Sale", days=10, **extra):
        _, made = self.api.listing("POST", [], {
            "release_id": release_id, "price": price, "condition": condition, "status": status,
            **extra})
        self.api.listings[made["listing_id"]]["posted"] = ago(days)
        return made["listing_id"]

    def flags(self, *args):
        data = self.run_json("check", "--all", *args)
        return {x["listing_id"]: x["flag"] for x in data["listings"]}

    def test_draft_is_previewed_and_never_goes_live(self):
        command = ("draft", "1", "--price", "24.99", "--media", "vg+", "--sleeve", "generic",
                   "--comments", "Light hairlines, plays clean", "--offers", "--quantity", "2")
        preview = self.run_cli(*command)
        self.assertIn("24.99 USD, media Very Good Plus (VG+), sleeve Generic, 2 copies", preview)
        self.assertEqual(self.writes(), [])
        self.run_cli(*command, "--yes")
        listing = self.api.listings[501]
        self.assertEqual(
            (listing["status"], listing["condition"], listing["sleeve_condition"],
             listing["allow_offers"], listing["quantity"]), ("Draft", VGP, "Generic", True, 2))
        self.assertEqual(len(self.backups()), 1)
        self.assertIn("already have 1 listing", self.run_cli(*command))
        self.run_cli("publish", "501")
        self.assertEqual(listing["status"], "Draft")
        self.run_cli("publish", "501", "--yes")
        self.assertEqual((listing["status"], listing["quantity"]), ("For Sale", 2))

    def test_draft_rejects_bad_input(self):
        for extra in (("--price", "0", "--media", "VG+"), ("--price", "nan", "--media", "VG+"),
                      ("--price", "5"), ("--price", "5", "--media", "Generic"),
                      ("--price", "5", "--media", "VG+", "--quantity", "1.5")):
            self.run_cli("draft", "1", *extra, ok=False)
        self.run_cli("draft", ok=False)

    def test_drafts_from_file(self):
        path = Path(self.home.name) / "crate.csv"
        path.write_text("release_id,price,media_condition,sleeve_condition,comments,accept_offer\n"
                        '1,20,VG+,VG,"Ring wear, plays well",Y\n2,8.5,NM,,,\n3,9,VG,,,N\n',
                        encoding="utf-8")
        self.assertIn("preview of 3", self.run_cli("draft", "--file", str(path)))
        # The second listing fails: the first is kept, and the rest can be continued.
        original, calls = self.api.listing, []

        def listing(method, rest, body):
            if not rest:
                calls.append(body)
                if len(calls) == 2:
                    return 500, {"message": "oops"}
            return original(method, rest, body)

        self.api.listing = listing
        output = self.run_cli("draft", "--file", str(path), "--yes", ok=False)
        self.assertIn("Created 1 of 3", output)
        self.assertIn("--start 2", output)
        self.run_cli("draft", "--file", str(path), "--start", "2", "--yes")
        self.assertEqual([x["release"]["id"] for x in self.api.listings.values()], [1, 2, 3])
        self.assertEqual({x["status"] for x in self.api.listings.values()}, {"Draft"})
        path.write_text("release_id,price,media_condition\n1,20,VG+\n2,cheap,NM\n")
        self.assertIn("Row 2: price", self.run_cli("draft", "--file", str(path), ok=False))
        path.write_text("release_id,cost\n1,20\n")
        self.assertIn("Unknown column", self.run_cli("draft", "--file", str(path), ok=False))
        self.run_cli("draft", "--file", str(path), "--start", "0", ok=False)

    def test_price_change_keeps_quantity_and_posted_date(self):
        listing_id = self.sell(1, 30, quantity=4)
        self.run_cli("sync")
        self.run_cli("edit", str(listing_id), "--comments", "New sleeve", "--yes")
        listing = self.api.listings[listing_id]
        self.assertEqual((listing["quantity"], listing["comments"]), (4, "New sleeve"))
        self.assertNotEqual(listing["posted"], "reset")
        self.assertIn("newly posted", self.run_cli("price", f"{listing_id}:22"))
        self.run_cli("price", f"{listing_id}:22", "--yes")
        self.assertEqual((listing["price"]["value"], listing["quantity"]), (22, 4))
        self.assertIn("Nothing to change", self.run_cli("price", f"{listing_id}:22"))
        self.run_cli("price", "-", "--yes", stdin=f"{listing_id}:19.5\n")
        self.assertEqual(listing["price"]["value"], 19.5)

    def test_edit_stops_when_a_listing_changed_or_sold(self):
        first, second = self.sell(1, 30), self.sell(2, 10)
        self.run_cli("sync")
        self.api.listings[second]["status"] = "Sold"
        output = self.run_cli("price", f"{first}:25", f"{second}:9", "--yes", ok=False)
        self.assertIn("changed or sold", output)
        self.assertEqual(self.writes(), [])

    def test_check(self):
        ids = {
            "high": self.sell(1, 60), "low": self.sell(2, 10), "in line": self.sell(3, 22),
            "not moving": self.sell(4, 21, days=400)}
        self.run_cli("sync")
        self.assertEqual(self.flags(), {v: k for k, v in ids.items()})
        calls = len(self.api.log)
        self.flags()  # prices are fresh, so this makes no requests
        self.assertEqual(len(self.api.log), calls)
        self.assertNotIn("in line  ", self.run_cli("check"))

    def test_check_with_past_sales_only(self):
        self.api.has_seller_settings = False
        worn = self.sell(1, 12, "Good (G)")
        clean = self.sell(1, 90, NM)
        plain = self.sell(1, 90, VGP)
        far = self.sell(2, 40)
        self.run_cli("sync")
        self.run_cli("sold", "1:10:40:100")
        self.assertEqual(self.flags(), {
            worn: "in line", clean: "in line", plain: "high", far: "check: far above cheapest"})
        self.run_cli("sold", "1:50:40:100", ok=False)

    def test_check_continues_where_it_stopped(self):
        for release_id in (1, 2, 3, 4, 5):
            self.sell(release_id, release_id * 10)
        self.run_cli("sync")
        self.assertIn("2 listings not checked yet", self.run_cli("check", "--fetch", "3"))
        self.assertEqual(len(self.flags("--fetch", "3")), 5)

    def test_other_currencies(self):
        self.api.currency = "JPY"
        self.api.has_seller_settings = True
        listing_id = self.sell(1, 60)
        self.run_cli("sync")
        self.assertEqual(self.flags(), {listing_id: "high"})
        # A median in dollars says nothing about a price in yen, so it is not used.
        self.run_cli("sold", "1:10:40:100")
        quote = self.run_json("quote", "1:NM")[0]
        self.assertEqual((quote["currency"], quote["start_from"], quote["median"]),
                         ("JPY", 50, None))
        self.assertIn("Start from 50 JPY", self.run_cli("quote", "1:NM"))

    def test_currency_comes_from_seller_settings_not_profile(self):
        self.api.currency = "EUR"  # the simulated profile says USD
        self.assertIn("5.00 EUR", self.run_cli("draft", "1", "--price", "5", "--media", "NM"))

    def test_quote_shows_fee(self):
        quote = self.run_json("quote", "1:VG+")[0]
        self.assertEqual((quote["start_from"], quote["fee"], quote["after_fee"]),
                         (20.0, 1.8, 18.2))
        self.api.has_seller_settings = False
        self.api.nothing_for_sale = True
        self.assertIsNone(self.run_json("quote", "1")[0]["start_from"])
        self.assertIn("nothing to go on", self.run_cli("quote", "1"))

    def test_restore(self):
        kept, removed, sold = self.sell(1, 30, quantity=3), self.sell(2, 10), self.sell(3, 15)
        self.run_cli("sync")
        self.run_cli("backup")
        name = self.backups()[0].name
        self.run_cli("price", f"{kept}:5", "--yes")
        self.run_cli("delete", str(removed), "--yes")
        self.api.listings[sold]["status"] = "Sold"
        self.assertIn("Leaving out 1", self.run_cli("restore", name))
        self.run_cli("restore", name, "--yes")
        self.assertEqual(self.api.listings[kept]["price"]["value"], 30)
        self.assertEqual(self.api.listings[kept]["quantity"], 3)
        again = [x for x in self.api.listings.values() if x["release"]["id"] == 2]
        self.assertEqual([(x["status"], x["price"]["value"]) for x in again], [("Draft", 10)])
        self.assertIn("already match", self.run_cli("restore", name))
        self.assertIn("seller.py restore", self.run_cli("restore", name, script="discogs.py",
                                                        ok=False))
        self.assertIn("seller backup", self.run_cli("backup", "--list", script="discogs.py"))

    def test_pending_listings(self):
        self.api.unverified = True
        listing_id = self.sell(1, 30, status="Draft")
        self.run_cli("sync")
        self.assertIn("1 of them are Pending", self.run_cli("publish", str(listing_id), "--yes"))
        self.assertEqual(self.run_cli("listings", "--status", "Pending", "--ids").split(),
                         [str(listing_id)])
        self.assertIn("1 Pending", self.run_cli("sync"))
        before = self.writes()
        for command in (("price", f"{listing_id}:5"), ("publish", str(listing_id)),
                        ("unpublish", str(listing_id))):
            self.assertIn("Pending", self.run_cli(*command, "--yes", ok=False))
        self.assertEqual(self.writes(), before)

    def test_restore_with_pending_listings(self):
        listing_id = self.sell(1, 30, status="Pending")
        self.run_cli("backup")
        name = self.backups()[0].name
        listing = self.api.listings[listing_id]
        listing["comments"] = "Changed on the site"
        output = self.run_cli("restore", name, "--yes")
        self.assertIn("Leaving out 1 Pending", output)
        self.assertNotIn("already match", output)
        self.assertEqual(self.writes(), [])
        # Approved since the backup: that must not be undone.
        listing.update(status="For Sale", comments="")
        self.assertIn("already match", self.run_cli("restore", name, "--yes"))
        listing["comments"] = "Changed on the site"
        self.run_cli("restore", name, "--yes")
        self.assertEqual((listing["status"], listing["comments"]), ("For Sale", ""))
        del self.api.listings[listing_id]
        self.run_cli("restore", name, "--yes")
        self.assertEqual([x["status"] for x in self.api.listings.values()], ["Draft"])

    def write_file(self, text):
        path = Path(self.home.name) / "bulk.csv"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_bulk_export(self):
        target = Path(self.home.name) / "out.csv"
        self.assertIn("Wrote 1 listings", self.run_cli("bulk-export", str(target)))
        self.assertIn(b"two", target.read_bytes())
        self.assertIn("exists", self.run_cli("bulk-export", str(target), ok=False))
        self.assertEqual(self.backups(), [])
        self.assertEqual(self.run_json("bulk-status")[0]["status"], "success")

    def test_bulk_add(self):
        name = self.write_file('release_id,price,media_condition,comments\n'
                               '1,20,VG+,"Hairlines, plays fine £"\n2,8.5,NM,\n')
        output = self.run_cli("bulk-upload", "add", name)
        self.assertIn("ON SALE AT ONCE", output)
        self.assertIn("Miles Davis - Kind Of Blue", output)
        self.assertEqual(self.writes(), [])
        self.assertIn("2 of 2", self.run_cli("bulk-upload", "add", name, "--yes"))
        action, rows = self.api.uploads[0]
        self.assertEqual((action, rows[0]["media_condition"], rows[0]["comments"]),
                         ("add", VGP, "Hairlines, plays fine £"))
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(len(self.run_json("listings")), 2)
        name = self.write_file("release_id,price,media_condition,quantity\n1,20,VG+,3\n")
        self.assertIn("draft --file", self.run_cli("bulk-upload", "add", name, "--yes", ok=False))

    def test_bulk_change(self):
        first = self.sell(1, 30, comments="Old", location="Box 1")
        second = self.sell(2, 10)
        self.run_cli("sync")
        name = self.write_file(f"listing_id,artist,price,comments\n{first},x,25,\n{second},x,10,\n")
        output = self.run_cli("bulk-upload", "change", name)
        self.assertIn("30.00 USD -> 25.00 USD", output)
        self.assertIn("preview of 1 listing", output)
        output = self.run_cli("bulk-upload", "change", name, "--yes")
        self.assertIn("1 of 1", output)
        self.assertNotIn("OTHER", output)
        listing = self.api.listings[first]
        self.assertEqual((listing["price"]["value"], listing["comments"], listing["location"]),
                         (25, "Old", "Box 1"))
        self.run_cli("restore", self.backups()[0].name, "--yes")
        self.assertEqual(listing["price"]["value"], 30)

    def test_bulk_change_reports_other_changes(self):
        first, second = self.sell(1, 30), self.sell(2, 10)
        self.run_cli("sync")
        self.api.upload_side_effect = lambda: self.api.listings[second].update(comments="gone")
        name = self.write_file(f"listing_id,price\n{first},25\n")
        output = self.run_cli("bulk-upload", "change", name, "--yes")
        self.assertIn(f"OTHER LISTINGS ALSO CHANGED, SOLD OR APPEARED: {second}", output)

    def test_bulk_change_refuses_what_is_unsafe(self):
        draft, many = self.sell(1, 30, status="Draft"), self.sell(2, 10, quantity=2)
        twin = self.sell(4, 10)
        self.sell(4, 12)
        self.run_cli("sync")
        for listing_id, reason in ((draft, "not on sale"), (many, "several copies"),
                                   (twin, "same release"), ("x", "not a number"),
                                   (999, "No current listing")):
            name = self.write_file(f"listing_id,price\n{listing_id},5\n")
            self.assertIn(reason, self.run_cli("bulk-upload", "change", name, "--yes", ok=False))
        self.assertEqual(self.api.uploads, [])

    def test_bulk_delete(self):
        first, second = self.sell(1, 30), self.sell(2, 10)
        self.run_cli("sync")
        name = self.write_file(f"listing_id\n{first}\n")
        self.assertIn("DELETE", self.run_cli("bulk-upload", "delete", name))
        self.assertIn("1 of 1", self.run_cli("bulk-upload", "delete", name, "--yes"))
        self.assertEqual(list(self.api.listings), [second])
        name = self.write_file(f"listing_id\n{second}\n")
        self.api.upload_finishes = False
        output = self.run_cli("bulk-upload", "delete", name, "--yes", "--wait", "1")
        self.assertIn("Don't upload it again", output)

    def add_order(self, number, status="Payment Received", seller="tester"):
        order_id = f"77-{number}"
        self.api.orders[order_id] = {
            "id": order_id, "status": status, "created": f"2026-12-{number:02}T10:00:00-08:00",
            "next_status": ["Shipped", "Refund Sent"], "seller": {"username": seller},
            "buyer": {"username": "buyer"}, "total": {"value": 25.0, "currency": "USD"},
            "shipping": {"value": 5.0, "currency": "USD", "method": "Standard"},
            "fee": {"value": 2.25, "currency": "USD"}, "shipping_address": "1 Secret Street",
            "items": [{"id": 501, "release": {"id": 1, "description": "Kind Of Blue"},
                       "price": {"value": 20.0, "currency": "USD"},
                       "media_condition": VGP, "sleeve_condition": VGP}]}
        return order_id

    def test_orders_are_shown_but_not_stored(self):
        for number, status in ((3, "Payment Received"), (1, "In Progress"), (2, "Shipped")):
            self.add_order(number, status)
        self.assertEqual([x["order_id"] for x in self.run_json("orders")],
                         ["77-3", "77-2", "77-1"])
        self.assertEqual([x["order_id"] for x in self.run_json("orders", "--to-ship")],
                         ["77-1", "77-3"])
        output = self.run_cli("order", "77-3")
        for text in ("1 Secret Street", "Kind Of Blue", "20.00 USD", "Can change to: Shipped"):
            self.assertIn(text, output)
        self.assertIn("not found", self.run_cli("order", "77-9", ok=False))
        self.assertIn("not an order id", self.run_cli("order", "../x", ok=False))
        self.assertEqual(self.writes(), [])
        self.assertNotIn(b"Secret", (Path(self.home.name) / "collection.db").read_bytes())

    def test_order_status_and_message(self):
        first, second = self.add_order(1), self.add_order(2)
        change = ("order-update", first, second, "--status", "Shipped", "--message", "On its way")
        output = self.run_cli(*change)
        self.assertIn("On its way", output)
        self.assertIn("can't be taken back", output)
        self.assertEqual(self.writes(), [])
        self.run_cli(*change, "--yes")
        body = {"message": "On its way", "status": "Shipped"}
        self.assertEqual(self.writes(), [
            ("POST", f"/marketplace/orders/{x}/messages", body) for x in (first, second)])
        backup, = self.backups()
        self.assertNotIn(b"Secret", gzip.decompress(backup.read_bytes()))
        for script in ("seller.py", "discogs.py"):
            self.assertIn("can't be undone",
                          self.run_cli("restore", backup.name, script=script, ok=False))

    def test_order_shipping_and_tracking(self):
        order_id = self.add_order(1, "New Order")
        self.assertIn("INVOICE", self.run_cli("order-update", order_id, "--shipping", "7.5"))
        self.run_cli("order-update", order_id, "--shipping", "7.5", "--yes")
        self.run_cli("order-update", order_id, "--tracking", "9400", "--carrier", "USPS", "--yes")
        self.run_cli("order-update", order_id, "--status", "Shipped", "--yes")
        path = f"/marketplace/orders/{order_id}"
        self.assertEqual(self.writes(), [
            ("POST", path, {"shipping": 7.5}),
            ("POST", path, {"tracking": {"number": "9400", "carrier": "USPS"}}),
            ("POST", path, {"status": "Shipped"})])
        self.assertIn("can't be changed",
                      self.run_cli("order-update", order_id, "--shipping", "9", ok=False))

    def test_order_updates_that_are_refused(self):
        order_id, bought = self.add_order(1), self.add_order(2, seller="someone")
        for arguments, reason in (
                ((order_id, "--status", "New Order"), "can only change to: Shipped"),
                ((bought, "--status", "Shipped"), "not the seller"),
                ((order_id,), "Say what to do"),
                ((order_id, "--message", " "), "empty"),
                ((order_id, "--shipping", "5", "--status", "Shipped"), "by themselves"),
                ((order_id, "--shipping", "-5"), "above zero")):
            self.assertIn(reason, self.run_cli("order-update", *arguments, "--yes", ok=False))
        self.assertEqual(self.writes(), [])

    def test_order_update_stops_when_one_fails(self):
        first, second = self.add_order(1), self.add_order(2)
        original = self.api.order

        def failing(method, rest, query, body):
            if method == "POST" and rest[0] == second:
                return 500, {"message": "oops"}
            return original(method, rest, query, body)
        self.api.order = failing
        output = self.run_cli("order-update", first, second, "--status", "Shipped", "--yes",
                              ok=False)
        self.assertIn("Updated 1 of 2", output)
        self.assertIn(f"Not confirmed: {second}", output)
        self.assertEqual(len(self.writes()), 2)

    def test_collection_backup_is_not_a_listing_backup(self):
        self.run_cli("backup", script="discogs.py")
        self.assertIn("discogs.py restore",
                      self.run_cli("restore", self.backups()[0].name, ok=False))

    def test_no_backup_means_no_change(self):
        listing_id = self.sell(1, 30)
        self.run_cli("sync")
        (Path(self.home.name) / "backups").write_text("in the way")
        for command in (("price", f"{listing_id}:5"), ("delete", str(listing_id)),
                        ("unpublish", str(listing_id)),
                        ("draft", "1", "--price", "5", "--media", "NM")):
            self.assertIn("nothing was changed", self.run_cli(*command, "--yes", ok=False))
        self.assertEqual(self.writes(), [])

    def test_listings_search_and_limits(self):
        for number in range(12):
            self.sell(1 + number % 5, 10 + number, location=f"Box {number}")
        self.run_cli("sync")
        self.assertEqual(len(self.run_cli("listings", "--ids").split()), 12)
        self.assertEqual(self.run_cli("listings", "box", "11", "--ids").split(), ["512"])
        ids = self.run_cli("listings", "--ids")
        self.assertIn("over the limit", self.run_cli("delete", "-", stdin=ids, ok=False))
        self.assertIn("may have sold", self.run_cli("price", "9:5", ok=False))


if __name__ == "__main__":
    unittest.main()
