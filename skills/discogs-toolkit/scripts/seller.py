#!/usr/bin/env python3
"""Draft, price and manage Discogs marketplace listings and orders.

Works beside discogs.py and shares its login, database and backups. New listings are
always created as drafts, so nothing goes on sale without the separate 'publish' command.
The one exception is 'bulk-upload add', as Discogs puts those on sale by itself.
Every command that changes Discogs previews first and needs --yes, and backs up all
current listings before the first change. Order updates reach the buyer and can't be undone.
"""
import argparse
import csv
import io
import json
import math
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from discogs import (
    GRADES, PER_MINUTE, ApiError, Failure, artist_credit, backup_dir, confirm, connect, emit,
    fetch_price, fold, format_text, get_meta, like, load_backup, log_change, main, now,
    progress, read_all, read_ids, set_meta, user_path, write_backup,
)

EDITABLE = ("For Sale", "Draft", "Expired")
# Published listings of a new seller are Pending until Discogs has checked their identity.
STATUSES = (*EDITABLE, "Pending")
SHOWN = 20  # rows of a bulk file that a preview prints
ORDER_STATUSES = (
    "New Order", "Buyer Contacted", "Invoice Sent", "Payment Pending", "Payment Received",
    "In Progress", "Shipped", "Refund Sent", "Cancelled (Non-Paying Buyer)",
    "Cancelled (Item Unavailable)", "Cancelled (Per Buyer's Request)")
TO_SHIP = ("Payment Received", "In Progress")
CARRIERS = ("UPS", "USPS", "DHL", "Deutsche Post", "La Poste", "Royal Mail", "PostNL",
            "DHL Germany", "Other")
SLEEVES = (*dict.fromkeys(GRADES.values()), "Generic", "Not Graded", "No Cover")
CLEAN = (GRADES["M"], GRADES["NM"])
WORN = (GRADES["VG"], GRADES["G+"], GRADES["G"], GRADES["F"], GRADES["P"])
NO_CENTS = ("JPY",)
CURRENCIES = ("USD", "GBP", "EUR", "CAD", "AUD", "JPY", "CHF", "MXN", "BRL", "NZD", "SEK", "ZAR")
# The names Discogs uses in its own inventory CSV files, so sellers can reuse those.
CSV_COLUMNS = ("release_id", "price", "media_condition", "sleeve_condition", "comments",
               "accept_offer", "location", "external_id", "weight", "format_quantity", "quantity")
FIELDS = ("condition", "sleeve_condition", "price", "comments", "allow_offers", "status",
          "quantity", "location", "external_id", "weight", "format_quantity")
LABELS = {"condition": "media", "sleeve_condition": "sleeve", "external_id": "private notes",
          "allow_offers": "offers"}


# ------------------------------------------------------------------ inventory


def listing_fields(raw):
    """The parts of a listing that can be edited, in the form the API takes them."""
    fields = {name: raw.get(name) for name in FIELDS}
    fields["price"] = (raw.get("price") or {}).get("value")
    fields["quantity"] = raw.get("quantity") or 1
    fields["allow_offers"] = bool(raw.get("allow_offers"))
    for name in ("comments", "location", "external_id"):
        fields[name] = raw.get(name) or ""
    return fields


def save_listing(db, raw):
    fields, release = listing_fields(raw), raw.get("release") or {}
    title = release.get("description") or release.get("title") or f"release {release.get('id')}"
    db.execute(
        "INSERT OR REPLACE INTO listings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (raw["id"], release.get("id"), title, raw["status"], fields["price"],
         (raw.get("price") or {}).get("currency"), fields["condition"],
         fields["sleeve_condition"], fields["comments"], int(fields["allow_offers"]),
         fields["quantity"], fields["location"], fields["external_id"], raw.get("posted"),
         json.dumps(raw, ensure_ascii=False)))


def read_inventory(client, username):
    """Every current listing. Sold and blocked ones are left out."""
    listings = {}
    for status in STATUSES:
        listings.update(read_all(client, f"{user_path(username)}/inventory", "listings", "id",
                                 status=status, sort="listed", sort_order="asc"))
    return listings


def same_listing(one, other):
    """Compare what a seller sets. Discogs may estimate the weight and count by itself."""
    estimated = ("weight", "format_quantity")
    return all(one[k] == other[k] for k in FIELDS if k not in estimated)


def store_inventory(db, listings):
    with db:
        db.execute("DELETE FROM listings")
        for raw in listings.values():
            save_listing(db, raw)
        set_meta(db, "listings_synced_at", now())


def require_listings(db):
    if not get_meta(db, "listings_synced_at"):
        raise Failure("No local copy of your listings yet. Run 'seller.py sync' first.")


def cmd_sync(args, db):
    client, username = connect(db)
    listings = read_inventory(client, username)
    store_inventory(db, listings)
    with db:
        set_meta(db, "username", username)
    counts = {status: sum(x["status"] == status for x in listings.values()) for status in STATUSES}
    print(f"Synced {len(listings)} listings for {username}: "
          + ", ".join(f"{n} {status}" for status, n in counts.items()))


def days_listed(posted):
    try:
        moment = datetime.fromisoformat((posted or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - moment).days


def cmd_listings(args, db):
    require_listings(db)
    where, values = ["1=1"], []
    for word in " ".join(args.text).split():
        where.append("fold(title || ' ' || COALESCE(comments, '') || ' ' || COALESCE(location, '')"
                     " || ' ' || COALESCE(private_notes, '')) LIKE ? ESCAPE '\\'")
        values.append(like(word))
    if args.status:
        where.append("fold(status) = fold(?)")
        values.append(args.status)
    order = {"title": "fold(title)", "price": "price DESC", "oldest": "posted"}[args.sort]
    rows = [dict(r) for r in db.execute(
        f"SELECT * FROM listings WHERE {' AND '.join(where)} ORDER BY {order}", values)]
    if args.ids:
        print("\n".join(str(r["listing_id"]) for r in rows))
        return
    for row in rows:
        del row["raw"]
        row["days"] = days_listed(row["posted"])
    shown = rows[: args.limit] if args.limit else rows
    emit(args, shown, ["listing_id", "title", "status", "price", "currency", "media", "sleeve",
                       "quantity", "days"], f"{len(rows)} listings, showing {len(shown)}")


# -------------------------------------------------------------------- pricing


def seller_currency(client, username, db, release_id):
    """Discogs prices listings in the currency of the seller's settings, which it doesn't
    state outright. Existing listings and price suggestions show it. The profile's currency
    is the one for buying, so it is only a last resort."""
    row = db.execute("SELECT currency FROM listings WHERE currency IS NOT NULL LIMIT 1").fetchone()
    if row:
        return row["currency"]
    try:
        for suggestion in client.get(f"/marketplace/price_suggestions/{release_id}").values():
            return suggestion["currency"]
    except ApiError as error:
        if error.status == 401:
            raise
    return client.get(user_path(username)).get("curr_abbr") or "USD"


def money(value, currency):
    if value is None:
        return "n/a"
    return f"{value:,.0f} {currency}" if currency in NO_CENTS else f"{value:,.2f} {currency}"


def round_price(value, currency):
    return round(value) if currency in NO_CENTS else round(value, 2)


def market(db, release_id, currency, media):
    """What is known locally about a release's price, in one currency only."""
    price = db.execute(
        "SELECT * FROM prices WHERE release_id = ? AND currency = ? ORDER BY fetched_at DESC",
        (release_id, currency)).fetchone()
    sale = db.execute("SELECT * FROM sales WHERE release_id = ? AND currency = ?",
                      (release_id, currency)).fetchone()
    suggestion = {}
    if price:
        suggestion = json.loads(price["suggestions"]).get(media) or {}
    return {
        "suggested": round_price(suggestion["value"], currency)
        if suggestion.get("currency") == currency else None,
        "low": sale["low"] if sale else None,
        "median": sale["median"] if sale else None,
        "high": sale["high"] if sale else None,
        "last_sold": sale["last_sold"] if sale else None,
        "lowest": price["lowest"] if price else None,
        "for_sale": (price["for_sale"] or 0) if price else None,
    }


def cmd_sold(args, db):
    """Record past sale prices read from release pages, as the API does not offer them."""
    rows = []
    for text in args.sales:
        parts = text.split(":")
        try:
            release_id, low, median, high = int(parts[0]), *map(float, parts[1:])
        except (ValueError, TypeError):
            raise Failure(f"'{text}' should look like 617727:21.51:40.51:70.21") from None
        if not (math.isfinite(high) and 0 <= low <= median <= high):
            raise Failure(f"'{text}' must be RELEASE_ID:LOW:MEDIAN:HIGH, in that order")
        rows.append((release_id, now()[:10], args.currency, low, median, high, args.last_sold))
    with db:
        db.executemany("INSERT OR REPLACE INTO sales VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    print(f"Saved past sales for {len(rows)} release(s) in {args.currency}.")


def parse_grade(text, choices=tuple(dict.fromkeys(GRADES.values()))):
    grade = GRADES.get(text.strip().upper(), text.strip())
    match = [c for c in choices if fold(c) == fold(grade)]
    if not match:
        raise Failure(f"Unknown condition '{text}'. Use one of: {', '.join(choices)}")
    return match[0]


def cmd_quote(args, db):
    """Gather what is needed to price a record, with the payout after the Discogs fee."""
    wanted = []
    for text in args.records:
        release_id, _, grade = text.partition(":")
        if not release_id.isdigit():
            raise Failure(f"'{text}' should look like 617727 or 617727:VG+")
        wanted.append((int(release_id), parse_grade(grade or "VG+"), bool(grade)))
    client, username = connect(db)
    currency = args.currency or seller_currency(client, username, db, wanted[0][0])
    rows = []
    for release_id, media, graded in wanted:
        data = client.get(f"/releases/{release_id}")
        fetch_price(client, db, release_id, currency)
        facts = market(db, release_id, currency, media)
        start, basis = None, "nothing to go on"
        for name, text in (("suggested", f"suggested price for {media}"),
                           ("median", "median past sale, all conditions"),
                           ("lowest", "lowest listing, any condition")):
            if facts[name]:
                start, basis = facts[name], text
                break
        fee = None
        if start:
            fee = client.get(f"/marketplace/fee/{start:.2f}/{currency}")["value"]
        community = data.get("community") or {}
        rows.append({
            "release_id": release_id,
            "record": f"{artist_credit(data.get('artists'))} - {data['title']}",
            "pressing": ", ".join(filter(None, (
                str(data.get("year") or ""), data.get("country"),
                (data.get("labels") or [{}])[0].get("catno"), format_text(data.get("formats"))))),
            "media": media, "grade_given": graded, "currency": currency, "start_from": start,
            "basis": basis, "fee": fee,
            "after_fee": round_price(start - fee, currency) if start else None, **facts,
            "have": community.get("have"), "want": community.get("want"),
            "page": f"https://www.discogs.com/release/{release_id}",
        })
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return
    for row in rows:
        print(f"{row['record']} ({row['pressing']}) [{row['release_id']}]")
        print(f"  Start from {money(row['start_from'], currency)}: {row['basis']}"
              + ("" if row["grade_given"] else ", VG+ assumed"))
        if row["fee"] is not None:
            print(f"  After the Discogs fee: {money(row['after_fee'], currency)}, before the fee "
                  "on shipping and payment costs")
        print(f"  Past sales: {money(row['low'], currency)} low, {money(row['median'], currency)} "
              f"median, {money(row['high'], currency)} high. Cheapest now: "
              f"{money(row['lowest'], currency)}, {row['for_sale']} for sale")
        print(f"  {row['have']} have, {row['want']} want. {row['page']}")


def review(price, media, quantity, days, facts, slow_days):
    """Judge one listing. Returns (flag, reference price, reason)."""
    slow = days is not None and days >= slow_days
    lowest, copies = facts["lowest"], facts["for_sale"]
    if facts["suggested"]:
        reference, reason = facts["suggested"], f"suggested for {media}"
        high, low = price > 1.4 * reference, price < 0.7 * reference
    elif facts["median"]:
        # Sales cover all conditions, so a clean copy may reach the top and a worn one may not.
        reference, reason = facts["median"], "median past sale"
        ceiling = max(facts["high"], 1.4 * reference) if media in CLEAN else 1.4 * reference
        high = price > ceiling
        low = price < 0.7 * reference and media not in WORN
    elif lowest and copies and copies > quantity:
        reason = "lowest listing, any condition"
        if price > 2.5 * lowest:
            return "check: far above cheapest", None, reason
        return ("not moving" if slow else "no clear problem"), None, reason
    elif copies:
        return ("not moving" if slow else "no clear problem"), None, "yours is the only one for sale"
    else:
        return "no price data", None, "nothing to compare with"
    if high or low:
        return ("high" if high else "low"), reference, reason
    return ("not moving" if slow else "in line"), reference, reason


def cmd_check(args, db):
    require_listings(db)
    rows = db.execute("SELECT * FROM listings WHERE status = 'For Sale'").fetchall()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=args.max_age)).strftime("%Y-%m-%d")
    fresh = {(r["release_id"], r["currency"]) for r in db.execute(
        "SELECT release_id, currency FROM prices WHERE fetched_at >= ?", (cutoff,))}
    # Highest prices first, as that is where a wrong price costs most.
    pending = list(dict.fromkeys(
        (r["release_id"], r["currency"]) for r in sorted(rows, key=lambda r: -(r["price"] or 0))
        if (r["release_id"], r["currency"]) not in fresh))
    batch = pending[: args.fetch] if args.fetch >= 0 else pending
    if batch:
        progress(f"{len(pending)} releases need current prices. Fetching {len(batch)}, about "
                 f"{max(1, math.ceil(len(batch) * 2 / PER_MINUTE))} min.")
        client, _ = connect(db)
        for index, (release_id, currency) in enumerate(batch, 1):
            fetch_price(client, db, release_id, currency)
            if index % 25 == 0:
                progress(f"  {index} of {len(batch)}")
    waiting = set(pending[len(batch):])
    results = []
    for row in rows:
        if (row["release_id"], row["currency"]) in waiting:
            continue
        facts = market(db, row["release_id"], row["currency"], row["media"])
        days = days_listed(row["posted"])
        flag, reference, reason = review(
            row["price"], row["media"], row["quantity"], days, facts, args.slow_days)
        results.append({
            "listing_id": row["listing_id"], "release_id": row["release_id"],
            "title": row["title"], "media": row["media"], "price": row["price"],
            "currency": row["currency"], "flag": flag, "compare": reference, "basis": reason,
            "lowest": facts["lowest"], "for_sale": facts["for_sale"], "median": facts["median"],
            "high": facts["high"], "last_sold": facts["last_sold"], "days": days,
            "page": f"https://www.discogs.com/release/{row['release_id']}"})
    order = ["high", "low", "check: far above cheapest", "not moving", "no price data",
             "no clear problem", "in line"]
    results.sort(key=lambda r: (order.index(r["flag"]), -(r["price"] or 0)))
    counts = {flag: sum(r["flag"] == flag for r in results) for flag in order}
    shown = results if args.all else [
        r for r in results if r["flag"] not in ("in line", "no clear problem")]
    total = len(shown)
    shown = shown[: args.limit] if args.limit else shown
    if args.json:
        print(json.dumps({"counts": counts, "not_checked_yet": len(rows) - len(results),
                          "listings": shown}, ensure_ascii=False, indent=1))
        return
    footer = ", ".join(f"{n} {flag}" for flag, n in counts.items() if n) or "Nothing for sale"
    if len(shown) < total:
        footer += f". Showing {len(shown)} of {total}, use --limit 0 for all"
    if waiting:
        footer += (f". {len(rows) - len(results)} listings not checked yet: run it again to "
                   "continue")
    emit(args, shown, ["listing_id", "title", "media", "price", "currency", "flag", "compare",
                       "basis", "lowest", "for_sale", "days"], footer)


# -------------------------------------------------------------------- editing


def positive(text, name):
    try:
        value = float(text)
    except (TypeError, ValueError):
        value = -1
    if not math.isfinite(value) or value <= 0:
        raise Failure(f"{name} must be a number above zero, not '{text}'")
    return value


def whole(text, name):
    value = positive(text, name)
    if value != int(value):
        raise Failure(f"{name} must be a whole number, not '{text}'")
    return int(value)


def parse_draft(row, where):
    """Turn one CSV row, or the command's own options, into the body for a new draft."""
    row = {k: (v or "").strip() for k, v in row.items() if k}
    try:
        if not row.get("release_id", "").isdigit():
            raise Failure("release_id is missing or not a number")
        body = {
            "release_id": int(row["release_id"]), "price": positive(row.get("price"), "price"),
            "condition": parse_grade(row.get("media_condition") or "missing"),
            "status": "Draft",
            "quantity": whole(row.get("quantity") or "1", "quantity"),
        }
        if row.get("sleeve_condition"):
            body["sleeve_condition"] = parse_grade(row["sleeve_condition"], SLEEVES)
        offers = row.get("accept_offer", "").upper()
        if offers not in ("", "Y", "N"):
            raise Failure("accept_offer must be Y or N")
        body["allow_offers"] = offers == "Y"
        for name in ("comments", "location", "external_id"):
            if row.get(name):
                body[name] = row[name]
        for name in ("weight", "format_quantity"):
            if row.get(name):
                body[name] = whole(row[name], name)
        return body
    except Failure as error:
        raise Failure(f"{where}: {error}") from None


def read_drafts(args):
    if not args.file:
        return [parse_draft({
            "release_id": args.release_id, "price": args.price, "media_condition": args.media,
            "sleeve_condition": args.sleeve, "comments": args.comments,
            "accept_offer": "Y" if args.offers else "N", "location": args.location,
            "external_id": args.private_notes, "quantity": args.quantity}, "Listing")]
    try:
        with open(Path(args.file).expanduser(), newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            unknown = set(reader.fieldnames or []) - set(CSV_COLUMNS)
            if unknown:
                raise Failure(f"Unknown column(s) {', '.join(map(str, unknown))}. "
                              f"Use: {', '.join(CSV_COLUMNS)}")
            rows = list(reader)
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise Failure(f"Cannot read {args.file}: {error}") from None
    # Every row is checked before the first draft is made.
    drafts = [parse_draft(row, f"Row {number}") for number, row in enumerate(rows, 1)]
    if not drafts[args.start - 1:]:
        raise Failure("No rows to list")
    return drafts[args.start - 1:]


def cmd_draft(args, db):
    if bool(args.file) == bool(args.release_id):
        raise Failure("Give either one RELEASE_ID with its options, or --file")
    if args.start < 1:
        raise Failure("--start counts rows from 1")
    drafts = read_drafts(args)
    client, username = connect(db)
    currency = seller_currency(client, username, db, drafts[0]["release_id"])
    releases, plan = {}, []
    for body in drafts:
        release_id = body["release_id"]
        if release_id not in releases:
            releases[release_id] = client.get(f"/releases/{release_id}")
        data = releases[release_id]
        listed = db.execute("SELECT COUNT(*) FROM listings WHERE release_id = ?",
                            (release_id,)).fetchone()[0]
        plan.append(
            f"DRAFT {artist_credit(data.get('artists'))} - {data['title']} "
            f"({data.get('year') or '?'}, {data.get('country') or '?'}, "
            f"{(data.get('labels') or [{}])[0].get('catno')}) [{release_id}]: "
            f"{money(body['price'], currency)}, media {body['condition']}, sleeve "
            f"{body.get('sleeve_condition', 'not given')}"
            + (f", {body['quantity']} copies" if body["quantity"] > 1 else "")
            + (f", \"{body['comments']}\"" if body.get("comments") else "")
            + (f" (you already have {listed} listing(s) of it)" if listed else "")
            + (" BLOCKED FROM SALE on Discogs" if data.get("blocked_from_sale") else ""))
    if not confirm(args, plan):
        print(f"Prices are in the currency of your Discogs seller settings, taken to be {currency}. "
              "Drafts are private until you publish them.")
        return
    backup_listings(client, username, db, "draft")
    done = 0
    try:
        for body in drafts:
            created = client.request("POST", "/marketplace/listings", body=body)
            done += 1
            data = releases[body["release_id"]]
            title = f"{artist_credit(data.get('artists'))} - {data['title']}"
            raw = {**body, "id": created["listing_id"], "posted": now(),
                   "price": {"value": body["price"], "currency": currency},
                   "release": {"id": body["release_id"], "description": title}}
            try:
                # Discogs fills in some details, such as the weight.
                raw = client.get(f"/marketplace/listings/{created['listing_id']}")
            except Failure:
                pass  # the draft exists either way, and the next sync corrects the local copy
            with db:
                save_listing(db, raw)
                log_listing(db, "drafted", created["listing_id"], body["release_id"], title, None,
                            body)
            print(f"Drafted {title} as listing {created['listing_id']}: "
                  f"https://www.discogs.com/sell/item/{created['listing_id']}")
    finally:
        print(f"Created {done} of {len(drafts)} draft(s).")
        if args.file and done < len(drafts):
            print(f"To continue after fixing the problem, add --start {args.start + done}")


def log_listing(db, kind, listing_id, release_id, title, before, after):
    log_change(db, "seller", kind, None, release_id, before, after)
    db.execute("UPDATE changes SET title = ? WHERE id = last_insert_rowid()",
               (f"{title} [listing {listing_id}]",))


def backup_listings(client, username, db, reason, listings=None):
    backup_dir(db)
    if listings is None:
        progress("Backing up your listings first")
        listings = read_inventory(client, username)
    write_backup(client, username, db, f"seller {reason}", f"{len(listings)} listings",
                 {"listings": list(listings.values())})
    store_inventory(db, listings)
    return listings


def select_listings(db, ids):
    require_listings(db)
    rows = []
    for listing_id in ids:
        row = db.execute("SELECT * FROM listings WHERE listing_id = ?", (listing_id,)).fetchone()
        if not row:
            raise Failure(f"No current listing {listing_id} in the local copy. It may have sold: "
                          "run 'seller.py sync'.")
        rows.append(row)
    return rows


def show(name, value, currency):
    return money(value, currency) if name == "price" else f"'{value}'"


def change_listings(args, db, changes, reason):
    """Preview and apply {listing_id: {field: new value}}."""
    rows, plan, wanted = select_listings(db, changes), [], {}
    pending = [str(r["listing_id"]) for r in rows if r["status"] == "Pending"]
    if pending:
        raise Failure(f"Pending, so Discogs won't let them be changed yet: {', '.join(pending)}. "
                      "They go on sale by themselves once Discogs approves the seller. If that "
                      "has happened, run 'seller.py sync'.")
    for row in rows:
        old = listing_fields(json.loads(row["raw"]))
        new = {k: v for k, v in changes[row["listing_id"]].items() if v != old[k]}
        if new:
            wanted[row["listing_id"]] = new
            plan.append(f"[{row['listing_id']}] {row['title']}: " + ", ".join(
                f"{LABELS.get(k, k)} {show(k, old[k], row['currency'])} -> "
                f"{show(k, v, row['currency'])}" for k, v in new.items()))
    if not plan:
        print("Nothing to change.")
        return
    if not confirm(args, plan):
        if any("price" in new for new in wanted.values()):
            print("Discogs treats a listing with a new price as newly posted.")
        return
    before = {r["listing_id"]: listing_fields(json.loads(r["raw"])) for r in rows}
    client, username = connect(db)
    live = backup_listings(client, username, db, reason)
    for listing_id in wanted:
        if listing_id not in live or not same_listing(listing_fields(live[listing_id]),
                                                      before[listing_id]):
            raise Failure(f"Listing {listing_id} changed or sold on Discogs since the last sync. "
                          "Nothing was changed, and the local copy is now up to date. Preview "
                          "again.")
    done = 0
    try:
        for listing_id, new in wanted.items():
            send_changes(client, db, live[listing_id], new)
            done += 1
    finally:
        print(f"Changed {done} of {len(wanted)} listing(s) on Discogs.")
        waiting = sum(r["status"] == "Pending" for r in db.execute("SELECT * FROM listings")
                      if r["listing_id"] in wanted)
        if waiting:
            print(f"{waiting} of them are Pending: they go on sale once Discogs has approved "
                  "the seller's identity.")


def send_changes(client, db, raw, new):
    # Without a quantity, Discogs can reset it to 1. A price is sent only when it changes,
    # because any price resets the date the listing was posted.
    old = listing_fields(raw)
    client.request("POST", f"/marketplace/listings/{raw['id']}",
                   body={"quantity": old["quantity"], **new})
    updated = {**raw, **new}
    if "price" in new:
        updated["price"] = {**(raw.get("price") or {}), "value": new["price"]}
        updated["posted"] = now()
    if new.get("status") == "For Sale":
        try:
            updated = client.get(f"/marketplace/listings/{raw['id']}")  # it may be Pending
        except Failure:
            pass  # the change was made either way, and the next sync corrects the local copy
    with db:
        save_listing(db, updated)
        title = db.execute("SELECT title FROM listings WHERE listing_id = ?",
                           (raw["id"],)).fetchone()["title"]
        log_listing(db, "listing edited", raw["id"], raw["release"]["id"], title,
                    {k: old[k] for k in new}, new)


def cmd_price(args, db):
    words = []
    for value in args.prices:
        words += sys.stdin.read().split() if value == "-" else [value]
    changes = {}
    for word in words:
        listing_id, _, price = word.partition(":")
        if not listing_id.isdigit():
            raise Failure(f"'{word}' should look like LISTING_ID:PRICE")
        changes[int(listing_id)] = {"price": positive(price, "price")}
    if not changes:
        raise Failure("No prices given")
    change_listings(args, db, changes, "price")


def cmd_edit(args, db):
    new = {}
    if args.media:
        new["condition"] = parse_grade(args.media)
    if args.sleeve:
        new["sleeve_condition"] = parse_grade(args.sleeve, SLEEVES)
    if args.offers:
        new["allow_offers"] = args.offers == "yes"
    if args.quantity is not None:
        new["quantity"] = whole(args.quantity, "quantity")
    for name, value in (("comments", args.comments), ("location", args.location),
                        ("external_id", args.private_notes)):
        if value is not None:
            new[name] = value
    if not new:
        raise Failure("Say what to change, such as --media or --comments")
    change_listings(args, db, {i: new for i in read_ids(args.ids)}, "edit")


def cmd_publish(args, db):
    change_listings(args, db, {i: {"status": "For Sale"} for i in read_ids(args.ids)}, "publish")


def cmd_unpublish(args, db):
    change_listings(args, db, {i: {"status": "Draft"} for i in read_ids(args.ids)}, "unpublish")


def cmd_delete(args, db):
    rows = select_listings(db, read_ids(args.ids))
    if not confirm(args, [f"DELETE listing [{r['listing_id']}] {r['title']}, {r['status']}, "
                          f"{money(r['price'], r['currency'])}" for r in rows]):
        return
    client, username = connect(db)
    live = backup_listings(client, username, db, "delete")
    done = 0
    try:
        for row in rows:
            if row["listing_id"] not in live:
                raise Failure(f"Listing {row['listing_id']} is no longer there. It may have sold.")
            client.request("DELETE", f"/marketplace/listings/{row['listing_id']}")
            done += 1
            with db:
                db.execute("DELETE FROM listings WHERE listing_id = ?", (row["listing_id"],))
                log_listing(db, "listing deleted", row["listing_id"], row["release_id"],
                            row["title"], json.loads(row["raw"]), None)
    finally:
        print(f"Deleted {done} of {len(rows)} listing(s).")


def cmd_backup(args, db):
    client, username = connect(db)
    backup_listings(client, username, db, "backup")


def cmd_restore(args, db):
    backup = load_backup(args.file, db)
    if "orders" in backup:
        raise Failure("That is only a record of orders. Changes to orders can't be undone.")
    if "listings" not in backup:
        raise Failure("That backup holds a collection. Use 'discogs.py restore' for it.")
    client, username = connect(db)
    if backup["username"] != username:
        raise Failure(f"That backup is of {backup['username']}, not {username}")
    only = set(read_ids(args.ids)) if args.ids else None
    old_listings = {x["id"]: x for x in backup["listings"]}
    if only and only - old_listings.keys():
        raise Failure("Not in that backup: "
                      + ", ".join(map(str, sorted(only - old_listings.keys()))))
    live = read_inventory(client, username)
    replaced = {r["old_id"]: r["new_id"] for r in db.execute("SELECT * FROM restored_listings")}
    edits, missing, plan, sold, pending = [], [], [], 0, 0
    for listing_id, old in old_listings.items():
        if only and listing_id not in only:
            continue
        current = listing_id
        while current not in live and current in replaced:
            current = replaced[current]
        was = listing_fields(old)
        currency = (old.get("price") or {}).get("currency")
        title = (old.get("release") or {}).get("description") or f"listing {listing_id}"
        if current in live:
            is_now = listing_fields(live[current])
            if current != listing_id:
                was["status"] = is_now["status"]  # it came back as a draft on purpose
            for fields in (was, is_now):
                if fields["status"] == "Pending":  # published, and only Discogs can set it
                    fields["status"] = "For Sale"
            new = {k: was[k] for k in FIELDS if was[k] != is_now[k] and was[k] is not None}
            if new and live[current]["status"] == "Pending":
                pending += 1
            elif new:
                edits.append((live[current], new))
                plan.append(f"[{current}] {title}: " + ", ".join(
                    f"{LABELS.get(k, k)} {show(k, is_now[k], currency)} -> {show(k, v, currency)}"
                    for k, v in new.items()))
            continue
        try:
            status = client.get(f"/marketplace/listings/{current}")["status"]
        except ApiError as error:
            if error.status != 404:
                raise
            status = "Deleted"
        if status != "Deleted":
            sold += 1  # sold, suspended or in violation, so it must not be listed again
            continue
        missing.append((listing_id, old))
        plan.append(f"LIST AGAIN AS A DRAFT: {title}, {money(was['price'], currency)}")
    if sold:
        print(f"Leaving out {sold} listing(s) that sold or that Discogs has blocked since then.")
    if pending:
        print(f"Leaving out {pending} Pending listing(s), which Discogs won't let be changed yet.")
    if not plan:
        print("Nothing to restore." if pending else "Your listings already match that backup.")
        return
    if not confirm(args, plan):
        print("Listings made since the backup are left alone.")
        return
    backup_listings(client, username, db, f"restore {Path(args.file).name}", live)
    for raw, new in edits:
        send_changes(client, db, raw, new)
    for listing_id, old in missing:
        body = {k: v for k, v in listing_fields(old).items() if v not in (None, "")}
        body.update(release_id=old["release"]["id"], status="Draft")
        created = client.request("POST", "/marketplace/listings", body=body)
        with db:
            db.execute("INSERT OR REPLACE INTO restored_listings VALUES (?, ?)",
                       (listing_id, created["listing_id"]))
    print(f"Restored {len(plan)} listing(s).")
    cmd_sync(args, db)


# ----------------------------------------------------------------- bulk files


def wait_for(client, path, seconds):
    """Discogs works through inventory files by itself. Return the job, finished or not."""
    deadline, pause = time.time() + seconds, 2
    while True:
        job = client.get(path)
        if job.get("finished_ts") or time.time() + pause > deadline:
            return job
        time.sleep(pause)
        pause = min(pause * 2, 20)


def cmd_bulk_export(args, db):
    client, _ = connect(db)
    target = Path(args.file).expanduser()
    if target.exists() and not args.force:
        raise Failure(f"{target} exists. Add --force to replace it.")
    # This makes a file and leaves the listings alone, so it needs no backup.
    headers, _ = client.send("POST", "/inventory/export", harmless=True)
    path = "/inventory/export/" + headers["Location"].rstrip("/").rsplit("/", 1)[1]
    progress("Discogs is preparing the file")
    job = wait_for(client, path, args.wait)
    if job.get("status") != "success":
        raise Failure(f"The export is not ready: {job.get('status')}. 'bulk-status' shows when it is.")
    content = client.send("GET", f"{path}/download")[1]
    try:
        target.write_bytes(content)
    except OSError as error:
        raise Failure(f"Cannot write {target}: {error}") from None
    rows = sum(1 for _ in csv.DictReader(content.decode("utf-8-sig").splitlines(True)))
    print(f"Wrote {rows} listings to {target}")


def cmd_bulk_status(args, db):
    client, _ = connect(db)
    rows = []
    for kind in ("upload", "export"):
        for job in client.get(f"/inventory/{kind}", per_page=20)["items"]:
            rows.append({"file": kind, "type": job.get("type"), "id": job["id"],
                         "created": job.get("created_ts"), "finished": job.get("finished_ts"),
                         "status": job.get("status"), "results": job.get("results")})
    emit(args, rows, ["file", "type", "id", "created", "finished", "status", "results"])


def read_bulk_rows(name):
    try:
        with open(Path(name).expanduser(), newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            columns = reader.fieldnames or []
            rows = list(reader)
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise Failure(f"Cannot read {name}: {error}") from None
    if not rows:
        raise Failure(f"{name} has no rows")
    if any(None in row for row in rows):
        raise Failure(f"{name} has rows with more cells than the header. Put text with commas "
                      "in quotation marks.")
    return columns, rows


def bulk_row(fields, release_id, listing_id=None):
    """One listing in the form of Discogs' own inventory files."""
    row = {
        "release_id": release_id, "price": fields["price"], "media_condition": fields["condition"],
        "sleeve_condition": fields.get("sleeve_condition") or "",
        "comments": fields.get("comments") or "",
        "accept_offer": "Y" if fields.get("allow_offers") else "N",
        "location": fields.get("location") or "", "external_id": fields.get("external_id") or "",
        "weight": weight_or_blank(fields.get("weight")),
        "format_quantity": weight_or_blank(fields.get("format_quantity")),
    }
    return row if listing_id is None else {"listing_id": listing_id, **row}


def weight_or_blank(value):
    """Listings can say 'auto' where a file only takes a number."""
    return value if isinstance(value, int) else ""


def write_csv(rows):
    out = io.StringIO()
    writer = csv.DictWriter(out, list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    content = out.getvalue().encode()
    if len(content) > 10_000_000:
        raise Failure("Discogs takes files up to 10 MB. Split this one.")
    return content


def plan_bulk_add(args, client, username, db):
    columns, rows = read_bulk_rows(args.file)
    unknown = set(columns) - set(CSV_COLUMNS)
    if unknown:
        raise Failure(f"Unknown column(s) {', '.join(map(str, unknown))}. "
                      f"Use: {', '.join(CSV_COLUMNS)}")
    bodies = [parse_draft(row, f"Row {number}") for number, row in enumerate(rows, 1)]
    if any(body["quantity"] > 1 for body in bodies):
        raise Failure("Discogs' bulk files don't document a quantity. Use 'draft --file' for "
                      "listings with several copies.")
    currency = seller_currency(client, username, db, bodies[0]["release_id"])
    plan = []
    for body in bodies[:SHOWN]:
        # Real titles show at once when a column has slipped.
        data = client.get(f"/releases/{body['release_id']}")
        plan.append(f"PUT ON SALE {artist_credit(data.get('artists'))} - {data['title']} "
                    f"[{body['release_id']}]: {money(body['price'], currency)}, media "
                    f"{body['condition']}, sleeve {body.get('sleeve_condition', 'not given')}")
    total = money(sum(b["price"] for b in bodies), currency)
    return bodies, plan, f"{len(bodies)} listings go ON SALE AT ONCE, not as drafts. Total {total}."


def plan_bulk_change(args, db):
    columns, rows = read_bulk_rows(args.file)
    if "listing_id" not in columns:
        raise Failure("The file needs a listing_id column, as 'bulk-export' writes it")
    names = {"price": "price", "media_condition": "condition",
             "sleeve_condition": "sleeve_condition", "comments": "comments",
             "accept_offer": "allow_offers", "location": "location", "external_id": "external_id",
             "weight": "weight", "format_quantity": "format_quantity"}
    changes = {}
    for number, row in enumerate(rows, 1):
        try:
            listing_id = (row["listing_id"] or "").strip()
            if not listing_id.isdigit():
                raise Failure("listing_id is missing or not a number")
            if int(listing_id) in changes:
                raise Failure(f"listing {listing_id} is in the file twice")
            new = {}
            for column, field in names.items():
                text = (row.get(column) or "").strip()
                if not text:
                    continue  # an empty cell leaves the listing as it is
                if field == "price":
                    new[field] = positive(text, "price")
                elif field in ("condition", "sleeve_condition"):
                    new[field] = parse_grade(text, SLEEVES) if "sleeve" in field else parse_grade(text)
                elif field == "allow_offers":
                    if text.upper() not in ("Y", "N"):
                        raise Failure("accept_offer must be Y or N")
                    new[field] = text.upper() == "Y"
                elif field in ("weight", "format_quantity"):
                    new[field] = whole(text, column)
                else:
                    new[field] = text
            changes[int(listing_id)] = new
        except Failure as error:
            raise Failure(f"Row {number}: {error}") from None
    plan, wanted = [], {}
    for row in select_listings(db, changes):
        old = listing_fields(json.loads(row["raw"]))
        new = {k: v for k, v in changes[row["listing_id"]].items() if v != old[k]}
        if not new:
            continue
        copies = db.execute("SELECT COUNT(*) FROM listings WHERE release_id = ?",
                            (row["release_id"],)).fetchone()[0]
        reason = ("is not on sale, and a bulk change would put it on sale"
                  if row["status"] != "For Sale" else
                  "has several copies, and a bulk change could reset that" if old["quantity"] > 1
                  else "is one of several listings of the same release, and Discogs may change "
                  "the wrong one" if copies > 1 else None)
        if reason:
            raise Failure(f"Listing {row['listing_id']} {reason}. Take it out of the file and "
                          "use 'price' or 'edit' for it.")
        wanted[row["listing_id"]] = new
        plan.append(f"[{row['listing_id']}] {row['title']}: " + ", ".join(
            f"{LABELS.get(k, k)} {show(k, old[k], row['currency'])} -> "
            f"{show(k, v, row['currency'])}" for k, v in new.items()))
    return wanted, plan


def plan_bulk_delete(args, db):
    columns, rows = read_bulk_rows(args.file)
    if "listing_id" not in columns:
        raise Failure("The file needs a listing_id column")
    wanted = read_ids([(row["listing_id"] or "").strip() or "missing" for row in rows])
    return wanted, [f"DELETE listing [{r['listing_id']}] {r['title']}, {r['status']}, "
                    f"{money(r['price'], r['currency'])}" for r in select_listings(db, wanted)]


def cmd_bulk_upload(args, db):
    client, username = connect(db)
    summary = None
    if args.action == "add":
        wanted, plan, summary = plan_bulk_add(args, client, username, db)
    elif args.action == "change":
        wanted, plan = plan_bulk_change(args, db)
    else:
        wanted, plan = plan_bulk_delete(args, db)
    if not wanted:
        print("Nothing to change.")
        return
    if len(wanted) > args.max:
        raise Failure(f"This would {args.action} {len(wanted)} listings, over the limit of "
                      f"{args.max}. Pass --max {len(wanted)} if that is intended.")
    for line in plan[:SHOWN]:
        print(f"  {line}")
    if len(wanted) > SHOWN:
        print(f"  ... and {len(wanted) - SHOWN} more")
    if summary:
        print(summary)
    if not args.yes:
        print(f"Nothing changed. This is a preview of {len(wanted)} listing(s) to {args.action}: "
              "add --yes to apply. Try a file with two or three rows first.")
        return

    old = {r["listing_id"]: listing_fields(json.loads(r["raw"]))
           for r in db.execute("SELECT listing_id, raw FROM listings")}
    before = backup_listings(client, username, db, f"bulk {args.action}")
    if args.action == "add":
        rows = [bulk_row(body, body["release_id"]) for body in wanted]
    else:
        for listing_id in wanted:
            if listing_id not in before or not same_listing(listing_fields(before[listing_id]),
                                                            old[listing_id]):
                raise Failure(f"Listing {listing_id} changed or sold on Discogs since the last "
                              "sync. Nothing was changed. Preview again.")
        rows = [{"listing_id": i} for i in wanted]
        if args.action == "change":
            # Every column is sent, so that none can be taken for cleared.
            rows = [bulk_row({**listing_fields(before[i]), **new}, before[i]["release"]["id"], i)
                    for i, new in wanted.items()]
    headers, _ = client.send("POST", f"/inventory/upload/{args.action}", csv_file=write_csv(rows))
    number = headers["Location"].rstrip("/").rsplit("/", 1)[1]
    print(f"Uploaded {len(rows)} rows as file {number}. Discogs is working through it.")
    job = wait_for(client, f"/inventory/upload/{number}", args.wait)
    if not job.get("finished_ts"):
        print("It isn't finished yet. Don't upload it again: look at 'bulk-status', and run "
              "'sync' once it has finished.")
        return
    print(f"Discogs finished: {job.get('status')}. {job.get('results') or ''}".rstrip())
    after = read_inventory(client, username)
    store_inventory(db, after)
    report_bulk(args.action, db, wanted, before, after)


def report_bulk(action, db, wanted, before, after):
    """Compare the inventory with what was asked for, instead of trusting the file's status."""
    new_ids, gone = after.keys() - before.keys(), before.keys() - after.keys()
    done, extra = 0, set()
    with db:
        if action == "add":
            done = len(new_ids)
            for i in sorted(new_ids):
                log_listing(db, "listing added in bulk", i, after[i]["release"]["id"],
                            after[i]["release"].get("description"), None, listing_fields(after[i]))
        for i, raw in before.items():
            was = listing_fields(raw)
            title, release_id = raw["release"].get("description"), raw["release"]["id"]
            if action == "delete" and i in wanted:
                if i in gone:
                    done += 1
                    log_listing(db, "listing deleted", i, release_id, title, raw, None)
                continue
            if i in gone:
                extra.add(i)
                continue
            expected = {**was, **(wanted[i] if action == "change" and i in wanted else {})}
            now_is = listing_fields(after[i])
            if same_listing(now_is, expected):
                if expected != was:
                    done += 1
                    log_listing(db, "listing edited", i, release_id, title, was, now_is)
            elif action != "change" or i not in wanted:
                extra.add(i)
        if action != "add":
            extra |= new_ids
    print(f"Checked: {done} of {len(wanted)} listing(s) are as asked.")
    if done < len(wanted):
        print("Discogs can take up to an hour. Run 'sync' later and look again before you "
              "upload anything twice.")
    if extra:
        print("OTHER LISTINGS ALSO CHANGED, SOLD OR APPEARED: "
              f"{', '.join(map(str, sorted(extra)[:SHOWN]))}. The backup from before the upload "
              "can put them back with 'restore'.")


# --------------------------------------------------------------------- orders


def order_money(amount):
    amount = amount or {}
    return money(amount.get("value"), amount.get("currency") or "")


def cmd_orders(args, db):
    """Orders are read live and never stored, as they hold buyers' personal details."""
    client, _ = connect(db)
    statuses = list(TO_SHIP) if args.to_ship else args.status or [None]
    since = None
    if args.since:
        try:
            since = datetime.strptime(args.since, "%Y-%m-%d").strftime("%Y-%m-%dT00:00:00Z")
        except ValueError:
            raise Failure("--since must be a date such as 2026-12-01") from None
    orders = {}
    for status in statuses:
        rows, _ = client.pages("/marketplace/orders", "orders", status=status,
                               created_after=since, sort="created", sort_order="desc")
        orders.update({row["id"]: row for row in rows})
    rows = [{
        "order_id": o["id"], "created": (o.get("created") or "")[:10], "status": o["status"],
        "buyer": (o.get("buyer") or {}).get("username"), "items": len(o.get("items") or []),
        "total": (o.get("total") or {}).get("value"),
        "currency": (o.get("total") or {}).get("currency"),
        "last_activity": (o.get("last_activity") or "")[:10],
    } for o in orders.values()]
    rows.sort(key=lambda r: r["created"], reverse=not args.to_ship)  # ship the oldest first
    shown = rows[: args.limit] if args.limit else rows
    emit(args, shown, ["order_id", "created", "status", "buyer", "items", "total", "currency",
                       "last_activity"], f"{len(rows)} orders, showing {len(shown)}")


def order_path(order_id):
    if not re.fullmatch(r"\d+-\d+", order_id):
        raise Failure(f"'{order_id}' is not an order id. They look like 12345-67.")
    return f"/marketplace/orders/{order_id}"


def cmd_order(args, db):
    client, _ = connect(db)
    path = order_path(args.order_id)
    order = client.get(path)
    messages, _ = client.pages(f"{path}/messages", "messages")
    if args.json:
        print(json.dumps({**order, "messages": messages}, ensure_ascii=False, indent=1))
        return
    shipping = order.get("shipping") or {}
    print(f"Order {order['id']}, {order['status']}, placed {(order.get('created') or '')[:10]}")
    print(f"https://www.discogs.com/sell/order/{order['id']}")
    print(f"Buyer: {(order.get('buyer') or {}).get('username')}")
    for item in order.get("items") or []:
        print(f"  {(item.get('release') or {}).get('description')}, {order_money(item.get('price'))}, "
              f"media {item.get('media_condition')}, sleeve {item.get('sleeve_condition')} "
              f"[listing {item['id']}]")
    print(f"Shipping: {order_money(shipping)}" + (f", {shipping['method']}"
                                                  if shipping.get("method") else ""))
    print(f"Total: {order_money(order.get('total'))}. Discogs fee: {order_money(order.get('fee'))}")
    tracking = order.get("tracking") or {}
    if tracking.get("number"):
        print(f"Tracking: {tracking.get('carrier') or ''} {tracking['number']}")
    print(f"Ship to:\n{order.get('shipping_address') or 'no address given'}")
    if order.get("additional_instructions"):
        print(f"Buyer's instructions: {order['additional_instructions']}")
    print(f"Can change to: {', '.join(order.get('next_status') or []) or 'nothing'}")
    print("\nMessages, newest first")
    for message in messages:
        sender = (message.get("from") or {}).get("username") or message.get("type")
        print(f"- {(message.get('timestamp') or '')[:16]} {sender}: {message.get('message')}")


def cmd_order_update(args, db):
    """Change a status, send a message, invoice shipping or add tracking. All reach the buyer."""
    if not (args.status or args.message or args.shipping or args.tracking):
        raise Failure("Say what to do: --status, --message, --shipping or --tracking")
    if (args.shipping or args.tracking) and (args.status or args.message
                                             or (args.shipping and args.tracking)):
        raise Failure("Discogs takes --shipping and --tracking only by themselves")
    if (args.shipping or args.tracking) and len(args.order_ids) > 1:
        raise Failure("--shipping and --tracking are for one order at a time")
    if args.carrier and not args.tracking:
        raise Failure("--carrier needs --tracking")
    text = sys.stdin.read() if args.message == "-" else args.message or ""
    text = text.strip()
    if args.message and not text:
        raise Failure("The message is empty")

    client, username = connect(db)
    orders, plan = [], []
    for order_id in dict.fromkeys(args.order_ids):
        order = client.get(order_path(order_id))
        if (order.get("seller") or {}).get("username") != username:
            raise Failure(f"You are not the seller of order {order_id}")
        buyer = (order.get("buyer") or {}).get("username")
        does = []
        if args.status:
            if args.status not in (order.get("next_status") or []):
                raise Failure(f"Order {order_id} is '{order['status']}' and can only change to: "
                              f"{', '.join(order.get('next_status') or []) or 'nothing'}")
            does.append(f"status {order['status']} -> {args.status}, and Discogs tells {buyer}")
        if text:
            does.append(f"send {buyer} this message:\n    " + text.replace("\n", "\n    "))
        if args.shipping:
            price = args.shipping.strip()
            amount = 0.0 if price in ("0", "0.00") else positive(price, "shipping")
            if order["status"].startswith(("Cancelled", "Payment Received", "Shipped")):
                raise Failure(f"Shipping can't be changed on an order that is '{order['status']}'")
            currency = (order.get("total") or {}).get("currency") or ""
            does.append(f"shipping {order_money(order.get('shipping'))} -> "
                        f"{money(amount, currency)}, and INVOICE {buyer}")
        if args.tracking:
            does.append(f"tracking number {args.carrier or ''} {args.tracking}".replace("  ", " "))
        orders.append(order)
        plan.append(f"Order {order_id}: " + "; ".join(does))
    if not confirm(args, plan):
        print("What reaches a buyer can't be taken back, and a backup can't undo it.")
        return
    # The standing rule is a record before every change. Addresses are left out of it.
    private = ("shipping_address", "additional_instructions")
    write_backup(client, username, db, "seller order update", f"{len(orders)} order(s), for the "
                 "record", {"orders": [{k: v for k, v in o.items() if k not in private}
                                       for o in orders]})
    done = 0
    try:
        for order in orders:
            path = f"/marketplace/orders/{order['id']}"
            if text:
                body = {"message": text, **({"status": args.status} if args.status else {})}
                client.request("POST", f"{path}/messages", body=body)
            elif args.status:
                body = {"status": args.status}
                client.request("POST", path, body=body)
            elif args.shipping:
                body = {"shipping": amount}
                client.request("POST", path, body=body)
            else:
                body = {"tracking": {"number": args.tracking,
                                     **({"carrier": args.carrier} if args.carrier else {})}}
                client.request("POST", path, body=body)
            done += 1
            with db:
                log_change(db, "seller", "order updated", None, None,
                           {"status": order["status"]}, body)
                db.execute("UPDATE changes SET title = ? WHERE id = last_insert_rowid()",
                           (f"Order {order['id']}",))
    finally:
        print(f"Updated {done} of {len(orders)} order(s).")
        if done < len(orders):
            print(f"Not confirmed: {', '.join(o['id'] for o in orders[done:])}. Look at the first "
                  "of them with 'order' before trying again, so the buyer isn't told twice.")


# --------------------------------------------------------------- command line


def build_parser():
    parser = argparse.ArgumentParser(prog="seller.py", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, function, text, output=False, edit=None):
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(function=function)
        if output:
            sub.add_argument("--json", action="store_true")
        if edit:
            sub.add_argument("--yes", action="store_true",
                             help="apply it; without this, only preview")
            sub.add_argument("--max", type=int, default=edit, help=f"refuse more ({edit})")
        return sub

    def ids(sub):
        sub.add_argument("ids", nargs="+", help="listing ids, or - to read them from stdin")

    command("sync", cmd_sync, "Copy your listings from Discogs")
    sub = command("listings", cmd_listings, "Search your listings", output=True)
    sub.add_argument("text", nargs="*", help="words in title, comments, location or private notes")
    sub.add_argument("--status", choices=STATUSES)
    sub.add_argument("--sort", choices=["title", "price", "oldest"], default="title")
    sub.add_argument("--ids", action="store_true", help="print only listing ids")
    sub.add_argument("--limit", type=int, default=50, help="default 50, 0 for all")

    sub = command("quote", cmd_quote, "Show what a record could sell for", output=True)
    sub.add_argument("records", nargs="+", metavar="RELEASE_ID[:GRADE]")
    sub.add_argument("--currency", type=str.upper, choices=CURRENCIES)
    sub = command("sold", cmd_sold, "Save past sale prices read from release pages")
    sub.add_argument("sales", nargs="+", metavar="RELEASE_ID:LOW:MEDIAN:HIGH")
    sub.add_argument("--currency", type=str.upper, choices=CURRENCIES, default="USD")
    sub.add_argument("--last-sold", help="date of the last sale")
    sub = command("check", cmd_check, "Find listings priced too high, too low or not moving",
                  output=True)
    sub.add_argument("--fetch", type=int, default=100,
                     help="releases to look up per run (100), 0 for none, -1 for all")
    sub.add_argument("--max-age", type=int, default=7, help="days before prices are refetched (7)")
    sub.add_argument("--slow-days", type=int, default=180,
                     help="days before a listing counts as not moving (180)")
    sub.add_argument("--all", action="store_true", help="include listings without a problem")
    sub.add_argument("--limit", type=int, default=50, help="default 50, 0 for all")

    sub = command("draft", cmd_draft, "Create draft listings, which stay private", edit=50)
    sub.add_argument("release_id", nargs="?")
    sub.add_argument("--price")
    sub.add_argument("--media", help="such as VG+")
    sub.add_argument("--sleeve", help="such as VG, or Generic, 'Not Graded' or 'No Cover'")
    sub.add_argument("--comments", help="condition notes that buyers see")
    sub.add_argument("--location", help="where you keep it; only you see this")
    sub.add_argument("--private-notes", help="only you see these")
    sub.add_argument("--offers", action="store_true", help="accept offers")
    sub.add_argument("--quantity", default="1")
    sub.add_argument("--file", help=f"CSV with the columns {', '.join(CSV_COLUMNS)}")
    sub.add_argument("--start", type=int, default=1, help="first CSV row to list (1)")

    sub = command("price", cmd_price, "Change prices", edit=50)
    sub.add_argument("prices", nargs="+", metavar="LISTING_ID:PRICE",
                     help="or - to read them from stdin")
    sub = command("edit", cmd_edit, "Change condition, comments and other details", edit=50)
    ids(sub)
    sub.add_argument("--media")
    sub.add_argument("--sleeve")
    sub.add_argument("--comments", help="use '' to clear")
    sub.add_argument("--location", help="use '' to clear")
    sub.add_argument("--private-notes", help="use '' to clear")
    sub.add_argument("--offers", choices=["yes", "no"])
    sub.add_argument("--quantity")
    ids(command("publish", cmd_publish, "Put drafts or expired listings on sale", edit=50))
    ids(command("unpublish", cmd_unpublish, "Take listings off sale, back to drafts", edit=50))
    ids(command("delete", cmd_delete, "Delete listings", edit=10))
    command("backup", cmd_backup, "Save a backup of your listings now")
    sub = command("restore", cmd_restore, "Put listings back to how a backup has them", edit=50)
    sub.add_argument("file", help="a file name from 'discogs.py backup --list'")
    sub.add_argument("ids", nargs="*", help="only these listing ids")

    sub = command("bulk-export", cmd_bulk_export, "Save Discogs' own CSV file of your inventory")
    sub.add_argument("file")
    sub.add_argument("--force", action="store_true", help="replace the file if it exists")
    sub.add_argument("--wait", type=int, default=300, help="seconds to wait for Discogs (300)")
    sub = command("bulk-upload", cmd_bulk_upload,
                  "Add, change or delete many listings with one CSV file", edit=100)
    sub.add_argument("action", choices=["add", "change", "delete"],
                     help="add puts the listings on sale at once")
    sub.add_argument("file")
    sub.add_argument("--wait", type=int, default=300, help="seconds to wait for Discogs (300)")
    command("bulk-status", cmd_bulk_status, "Show recent bulk files and their results", output=True)

    sub = command("orders", cmd_orders, "List your orders, newest first", output=True)
    sub.add_argument("--to-ship", action="store_true",
                     help="only paid orders that haven't shipped, oldest first")
    sub.add_argument("--status", action="append", metavar="STATUS",
                     help="such as 'New Order' or 'Payment Pending'; can be repeated",
                     choices=[*ORDER_STATUSES, "Cancelled", "Merged", "Order Changed",
                              "Cancelled (Refund Received)"])
    sub.add_argument("--since", help="only orders placed on or after this date")
    sub.add_argument("--limit", type=int, default=50, help="default 50, 0 for all")
    sub = command("order", cmd_order, "Show one order with its address and messages", output=True)
    sub.add_argument("order_id")
    sub = command("order-update", cmd_order_update,
                  "Change an order or message its buyer; this can't be undone", edit=10)
    sub.add_argument("order_ids", nargs="+", metavar="ORDER_ID")
    sub.add_argument("--status", metavar="STATUS", choices=ORDER_STATUSES,
                     help="one that 'order' lists under 'Can change to'")
    sub.add_argument("--message", help="text for the buyer, or - to read it from stdin")
    sub.add_argument("--shipping", help="set the shipping price, which invoices the buyer")
    sub.add_argument("--tracking", help="tracking number")
    sub.add_argument("--carrier", choices=CARRIERS)
    return parser


if __name__ == "__main__":
    main(build_parser())
