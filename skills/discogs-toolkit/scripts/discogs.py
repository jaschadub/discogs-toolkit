#!/usr/bin/env python3
"""Track, search, edit and analyze a Discogs collection.

Standard library only. The collection is mirrored into a local SQLite database,
so searching and analysis are instant and do not use the API. Every command that
changes the Discogs account prints a plan and does nothing unless --yes is given,
and saves a full backup before the first change.
"""
import argparse
import csv
import getpass
import gzip
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "1.8.1"
API = os.environ.get("DISCOGS_API", "https://api.discogs.com").rstrip("/")
USER_AGENT = f"DiscogsToolkit/{VERSION}"
PER_PAGE = 100
PER_MINUTE = 55  # Discogs allows 60. The rest is a margin.
UNCATEGORIZED = 1
FACETS = ("artist", "label", "genre", "style", "format", "description")
GRADES = {
    "M": "Mint (M)",
    "NM": "Near Mint (NM or M-)",
    "M-": "Near Mint (NM or M-)",
    "VG+": "Very Good Plus (VG+)",
    "VG": "Very Good (VG)",
    "G+": "Good Plus (G+)",
    "G": "Good (G)",
    "F": "Fair (F)",
    "P": "Poor (P)",
}


SANDBOX_HINT = ("If your assistant runs commands in a sandbox, approve running this one outside it, "
                "or see references/setup.md")


class Failure(Exception):
    """An expected problem, shown to the user as one line."""


class ApiError(Failure):
    def __init__(self, status, message):
        self.status = status
        super().__init__(f"Discogs returned {status}: {message}")


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fold(text):
    """Casefold and strip accents, so 'bjork' matches 'Björk'."""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def progress(message):
    print(message, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- API client


def own_folder(base):
    """This tool's folder in base. Versions before 1.5 called it discogs-collection, and that
    folder stays in use where it exists."""
    old = Path(base) / "discogs-collection"
    return old if old.is_dir() else Path(base) / "discogs-toolkit"


def token_file():
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return own_folder(base) / "token"


RELAY = (
    "Assistant: give the user both steps, with the link and the full command. In a cloud "
    "session, give the steps under 'In a cloud session' in references/setup.md instead."
)


def login_steps():
    """What the user has to do, with this script's real path, ready to be passed on as it is."""
    if os.name == "nt":
        command = f'python "{Path(__file__).resolve()}" login'
    else:
        command = f"python3 {shlex.quote(str(Path(__file__).resolve()))} login"
    return (
        '1. Open https://www.discogs.com/settings/developers and choose "Generate new token". '
        "The Consumer Key and Consumer Secret don't work here.\n"
        "2. Run this in your own terminal and paste the token at the hidden prompt, "
        f"not into the chat:\n\n   {command}\n"
    )


def load_token():
    token = os.environ.get("DISCOGS_TOKEN", "").strip()
    if not token and token_file().is_file():
        token = token_file().read_text().strip()
    if not token:
        raise Failure(
            "No Discogs token is saved yet. The user needs to do this once:\n\n"
            f"{login_steps()}\n{RELAY}"
        )
    return token


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects, so the token can never be forwarded to another host."""

    def redirect_request(self, *args, **kwargs):
        return None


class Pace:
    """Keeps every command that uses the same token under one shared limit, by noting the
    time of each request in a small file. Discogs counts requests in a moving minute."""

    def __init__(self, token):
        self.db = None
        name = hashlib.sha256(f"{API} {token}".encode()).hexdigest()[:16]
        base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
        folder = Path(base) / "discogs-toolkit"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(folder / f"requests-{name}.db", timeout=30,
                                      isolation_level=None)
            self.db.execute("CREATE TABLE IF NOT EXISTS sent (at REAL)")
        except (OSError, sqlite3.Error):
            self._use_memory()

    def _use_memory(self):
        """Without the file, at least this command keeps to the limit."""
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.execute("CREATE TABLE sent (at REAL)")

    def wait(self):
        """Return when one more request is allowed, and count it."""
        told = False
        while True:
            try:
                delay = self._reserve()
            except sqlite3.Error:
                self._use_memory()
                continue
            if not delay:
                return
            if delay > 3 and not told:
                progress(f"Waiting {delay:.0f}s to stay within Discogs' limit of 60 requests "
                         "a minute")
                told = True
            time.sleep(delay)

    def _reserve(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            moment = time.time()
            self.db.execute("DELETE FROM sent WHERE at < ? OR at > ?", (moment - 61, moment + 1))
            sent = [r[0] for r in self.db.execute("SELECT at FROM sent ORDER BY at DESC LIMIT ?",
                                                  (PER_MINUTE,))]
            if len(sent) < PER_MINUTE:
                self.db.execute("INSERT INTO sent VALUES (?)", (moment,))
                return 0
            return max(0.05, sent[-1] + 61 - moment)
        finally:
            self.db.execute("COMMIT")


class Client:
    def __init__(self, token):
        self.token = token
        self.opener = urllib.request.build_opener(NoRedirect)
        self.pace = Pace(token)
        self.pause = 0.0
        self.backup_made = False
        self.suggestions_work = True

    def request(self, method, path, params=None, body=None):
        raw = self.send(method, path, params, body)[1]
        return json.loads(raw) if raw.strip() else None

    def send(self, method, path, params=None, body=None, csv_file=None, harmless=False):
        """Return the response's headers and content. Only a request that changes nothing in the
        account may be called harmless, which lets it through without a backup."""
        if method != "GET" and not self.backup_made and not harmless:
            raise Failure("Refusing to change Discogs without a backup")
        url = API + path
        params = {k: v for k, v in (params or {}).items() if v is not None}
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "User-Agent": USER_AGENT,
            "Authorization": f"Discogs token={self.token}",
            "Accept": "application/vnd.discogs.v2.plaintext+json",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if csv_file is not None:
            mark = "----discogs-toolkit-" + hashlib.sha256(csv_file).hexdigest()[:32]
            headers["Content-Type"] = f"multipart/form-data; boundary={mark}"
            data = (f'--{mark}\r\nContent-Disposition: form-data; name="upload"; '
                    'filename="inventory.csv"\r\nContent-Type: text/csv\r\n\r\n').encode()
            data += csv_file + f"\r\n--{mark}--\r\n".encode()

        for attempt in range(6):
            if self.pause:
                time.sleep(self.pause)
                self.pause = 0.0
            self.pace.wait()
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self.opener.open(request, timeout=60) as response:
                    self._throttle(response.headers)
                    return response.headers, response.read()
            except urllib.error.HTTPError as error:
                message = self._message(error)
                self._throttle(error.headers)
                if error.code == 429 and attempt < 5:
                    wait = min(60, 5 * 2**attempt)
                    asked = error.headers.get("Retry-After") or ""
                    if asked.isdigit():
                        wait = min(120, max(wait, int(asked)))
                    progress(f"Rate limited by Discogs, waiting {wait}s")
                    time.sleep(wait)
                    continue
                # A write may have been applied before a 5xx, so only reads are retried.
                if error.code >= 500 and method == "GET" and attempt < 3:
                    time.sleep(2**attempt)
                    continue
                if error.code == 401:
                    message += f"\nDiscogs did not accept the token. To replace it:\n\n{login_steps()}\n{RELAY}"
                raise ApiError(error.code, message) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
                reason = getattr(error, "reason", error)
                refused_by_proxy = "Tunnel connection failed" in str(reason)
                if method == "GET" and attempt < 3 and not refused_by_proxy:
                    time.sleep(2**attempt)
                    continue
                hint = ""
                if refused_by_proxy:
                    hint = ". This environment's network settings must allow api.discogs.com"
                elif method != "GET":
                    hint = (". The change may or may not have been saved: "
                            + ("look at the order before trying again" if "/orders/" in path
                               else "run 'sync' to check"))
                else:
                    hint = f". {SANDBOX_HINT}"
                raise Failure(f"Could not reach Discogs: {reason}{hint}") from None
        raise Failure("Discogs kept rate limiting this client. Try again in a few minutes.")

    def _throttle(self, headers):
        """Slow down when the token is also being used elsewhere, such as on another computer."""
        try:
            remaining = int(headers.get("X-Discogs-Ratelimit-Remaining", ""))
        except ValueError:
            return
        if remaining <= 1:
            self.pause = 5.0
        elif remaining <= 10:
            self.pause = 1.0

    @staticmethod
    def _message(error):
        try:
            return json.loads(error.read()).get("message") or error.reason
        except (ValueError, AttributeError):
            return str(error.reason)

    def get(self, path, **params):
        return self.request("GET", path, params)

    def pages(self, path, key, **params):
        """Return every row of a paginated list, and the total Discogs reported."""
        rows, page = [], 1
        while True:
            data = self.get(path, page=page, per_page=PER_PAGE, **params)
            rows += data[key]
            paging = data["pagination"]
            if paging["pages"] > 1:
                progress(f"  {key}: {len(rows)} of {paging['items']}")
            if page >= paging["pages"]:
                return rows, paging["items"]
            page += 1


# ------------------------------------------------------------- local database

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS releases (
  release_id INTEGER PRIMARY KEY, master_id INTEGER, artist TEXT, title TEXT, year INTEGER,
  label TEXT, catno TEXT, format TEXT, thumb TEXT);
CREATE TABLE IF NOT EXISTS facets (
  release_id INTEGER, kind TEXT, value TEXT, PRIMARY KEY (release_id, kind, value)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS facets_by_value ON facets (kind, value);
CREATE TABLE IF NOT EXISTS items (
  instance_id INTEGER PRIMARY KEY, release_id INTEGER, folder_id INTEGER, rating INTEGER,
  date_added TEXT);
CREATE TABLE IF NOT EXISTS item_fields (
  instance_id INTEGER, field_id INTEGER, value TEXT, PRIMARY KEY (instance_id, field_id));
CREATE TABLE IF NOT EXISTS folders (folder_id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS fields (
  field_id INTEGER PRIMARY KEY, name TEXT, type TEXT, options TEXT);
CREATE TABLE IF NOT EXISTS wants (
  release_id INTEGER PRIMARY KEY, rating INTEGER, notes TEXT, date_added TEXT);
CREATE TABLE IF NOT EXISTS details (release_id INTEGER PRIMARY KEY, fetched_at TEXT, raw TEXT);
CREATE TABLE IF NOT EXISTS prices (
  release_id INTEGER, fetched_at TEXT, currency TEXT, lowest REAL, for_sale INTEGER,
  suggestions TEXT, PRIMARY KEY (release_id, fetched_at));
CREATE TABLE IF NOT EXISTS snapshots (
  taken_at TEXT PRIMARY KEY, items INTEGER, releases INTEGER, wants INTEGER,
  minimum TEXT, median TEXT, maximum TEXT);
CREATE TABLE IF NOT EXISTS changes (
  id INTEGER PRIMARY KEY, at TEXT, source TEXT, kind TEXT, instance_id INTEGER,
  release_id INTEGER, title TEXT, before TEXT, after TEXT);
CREATE TABLE IF NOT EXISTS restored (old_instance INTEGER PRIMARY KEY, new_instance INTEGER);
CREATE TABLE IF NOT EXISTS listings (
  listing_id INTEGER PRIMARY KEY, release_id INTEGER, title TEXT, status TEXT, price REAL,
  currency TEXT, media TEXT, sleeve TEXT, comments TEXT, allow_offers INTEGER, quantity INTEGER,
  location TEXT, private_notes TEXT, posted TEXT, raw TEXT);
CREATE TABLE IF NOT EXISTS sales (
  release_id INTEGER, recorded_at TEXT, currency TEXT, low REAL, median REAL, high REAL,
  last_sold TEXT, PRIMARY KEY (release_id, currency));
CREATE TABLE IF NOT EXISTS restored_listings (old_id INTEGER PRIMARY KEY, new_id INTEGER);
CREATE VIEW IF NOT EXISTS collection AS
  SELECT i.instance_id, i.release_id, r.master_id, r.artist, r.title, r.year, r.label, r.catno,
    r.format, f.name AS folder, i.rating, i.date_added,
    (SELECT value FROM item_fields x JOIN fields d USING (field_id)
      WHERE x.instance_id = i.instance_id AND d.name = 'Media Condition') AS media,
    (SELECT value FROM item_fields x JOIN fields d USING (field_id)
      WHERE x.instance_id = i.instance_id AND d.name = 'Sleeve Condition') AS sleeve,
    (SELECT value FROM item_fields x JOIN fields d USING (field_id)
      WHERE x.instance_id = i.instance_id AND d.name = 'Notes') AS notes
  FROM items i JOIN releases r USING (release_id) LEFT JOIN folders f USING (folder_id);
"""


def db_path():
    home = os.environ.get("DISCOGS_HOME")
    if not home:
        base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
        home = own_folder(base)
    return Path(home).expanduser() / "collection.db"


def on_network_drive(folder):
    """SQLite can fail partway through on network and FUSE mounts, so those need care."""
    if os.environ.get("DISCOGS_WORKING_COPY"):
        return True
    try:
        mounts = [line.split()[1:3] for line in Path("/proc/mounts").read_text().splitlines()]
    except OSError:
        return False
    folder = folder.resolve()
    inside = [(len(point), kind) for point, kind in mounts
              if Path(point) == folder or Path(point) in folder.parents]
    kind = max(inside, default=(0, ""))[1]
    return kind.startswith(("fuse", "nfs", "cifs", "smb", "9p"))


def run_command(args):
    """Run with the database in place, or on a local copy that is saved back afterwards."""
    path = db_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise Failure(f"Can't create the data folder {path.parent}: {error.strerror}. "
                      f"{SANDBOX_HINT}.") from None
    if not on_network_drive(path.parent):
        db = open_db(path)
        try:
            args.function(args, db)
        finally:
            db.close()
        return
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / path.name
        if path.exists():
            shutil.copyfile(path, copy)
        db = open_db(copy)
        before = db.total_changes
        try:
            args.function(args, db)
        finally:
            changed = db.total_changes != before
            db.close()
            if changed or not path.exists():
                partial = path.with_suffix(".partial")
                try:
                    shutil.copyfile(copy, partial)
                    partial.replace(path)
                except OSError as error:
                    raise Failure(f"Could not save the local copy to {path}: {error}. Changes "
                                  "already made on Discogs are kept. Run 'sync'.") from None


def open_db(path):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.create_function("fold", 1, fold, deterministic=True)
    db.executescript(SCHEMA)
    return db


def get_meta(db, key):
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))


def require_sync(db):
    if not get_meta(db, "synced_at"):
        raise Failure("The local copy is empty. Run 'sync' first.")


def clean_name(name):
    """Drop the '(2)' suffix Discogs uses to tell apart artists with the same name."""
    return re.sub(r"\s+\(\d+\)$", "", name or "")


def artist_credit(artists):
    parts = []
    for artist in artists or []:
        parts.append(clean_name(artist.get("anv") or artist.get("name")))
        join = (artist.get("join") or "").strip()
        if join:
            parts.append(join)
    return re.sub(r"\s+,", ",", " ".join(parts)).strip(" ,")


def unique(values):
    return list(dict.fromkeys(v for v in values if v))


def format_text(formats):
    texts = []
    for item in formats or []:
        quantity = str(item.get("qty") or "1")
        name = item.get("name", "")
        if quantity not in ("", "1"):
            name = f"{quantity}x{name}"
        texts.append(", ".join([name, *(item.get("descriptions") or [])]))
    return " + ".join(texts)


def save_release(db, info):
    labels = info.get("labels") or []
    formats = info.get("formats") or []
    db.execute(
        "INSERT OR REPLACE INTO releases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            info["id"],
            info.get("master_id") or None,
            artist_credit(info.get("artists")),
            info.get("title"),
            info.get("year") or None,
            ", ".join(unique(clean_name(x.get("name")) for x in labels)),
            ", ".join(unique(x.get("catno") for x in labels)),
            format_text(formats),
            info.get("thumb"),
        ),
    )
    facets = {
        "artist": [clean_name(x.get("name")) for x in info.get("artists") or []],
        "label": [clean_name(x.get("name")) for x in labels],
        "genre": info.get("genres") or [],
        "style": info.get("styles") or [],
        "format": [x.get("name") for x in formats],
        "description": [d for x in formats for d in x.get("descriptions") or []],
    }
    db.execute("DELETE FROM facets WHERE release_id = ?", (info["id"],))
    db.executemany(
        "INSERT OR IGNORE INTO facets VALUES (?, ?, ?)",
        [(info["id"], kind, value) for kind, values in facets.items() for value in unique(values)],
    )


def save_item(db, item):
    save_release(db, item["basic_information"])
    db.execute(
        "INSERT OR REPLACE INTO items VALUES (?, ?, ?, ?, ?)",
        (
            item["instance_id"],
            item["basic_information"]["id"],
            item["folder_id"],
            item.get("rating") or 0,
            item.get("date_added"),
        ),
    )
    db.execute("DELETE FROM item_fields WHERE instance_id = ?", (item["instance_id"],))
    db.executemany(
        "INSERT OR REPLACE INTO item_fields VALUES (?, ?, ?)",
        [
            (item["instance_id"], note["field_id"], note["value"])
            for note in item.get("notes") or []
            if note.get("value")
        ],
    )


def release_title(db, release_id):
    row = db.execute(
        "SELECT artist, title FROM releases WHERE release_id = ?", (release_id,)
    ).fetchone()
    return f"{row['artist']} - {row['title']}" if row else f"release {release_id}"


def item_states(db):
    """The editable state of every copy, keyed by instance id."""
    folders = {r["folder_id"]: r["name"] for r in db.execute("SELECT * FROM folders")}
    fields = {r["field_id"]: r["name"] for r in db.execute("SELECT * FROM fields")}
    states = {}
    for row in db.execute("SELECT * FROM items"):
        states[row["instance_id"]] = {
            "release_id": row["release_id"],
            "folder": folders.get(row["folder_id"], str(row["folder_id"])),
            "rating": row["rating"],
            "date_added": row["date_added"],
        }
    for row in db.execute("SELECT * FROM item_fields"):
        if row["instance_id"] in states:
            name = fields.get(row["field_id"], str(row["field_id"]))
            states[row["instance_id"]][name] = row["value"]
    return states


def log_change(db, source, kind, instance_id, release_id, before, after):
    db.execute(
        "INSERT INTO changes (at, source, kind, instance_id, release_id, title, before, after)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            now(), source, kind, instance_id, release_id, release_title(db, release_id),
            json.dumps(before, ensure_ascii=False) if before is not None else None,
            json.dumps(after, ensure_ascii=False) if after is not None else None,
        ),
    )


def log_differences(db, before, after):
    """Record what changed on Discogs since the previous sync."""
    counts = {"added": 0, "removed": 0, "edited": 0}
    for key in after.keys() - before.keys():
        log_change(db, "sync", "added", key, after[key]["release_id"], None, after[key])
        counts["added"] += 1
    for key in before.keys() - after.keys():
        log_change(db, "sync", "removed", key, before[key]["release_id"], before[key], None)
        counts["removed"] += 1
    for key in before.keys() & after.keys():
        old, new = before[key], after[key]
        changed = [k for k in old.keys() | new.keys()
                   if k != "date_added" and old.get(k) != new.get(k)]
        if changed:
            log_change(
                db, "sync", "edited", key, new["release_id"],
                {k: old.get(k) for k in changed}, {k: new.get(k) for k in changed},
            )
            counts["edited"] += 1
    return counts


# --------------------------------------------------------------------- output


def emit(args, rows, columns, footer=None):
    rows = [dict(r) for r in rows]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return
    if not rows:
        print("Nothing found.")
    else:
        cells = [[("" if r.get(c) is None else str(r.get(c))) for c in columns] for r in rows]
        cells = [[c if len(c) <= 48 else c[:47] + "…" for c in row] for row in cells]
        widths = [max(len(c), *(len(r[i]) for r in cells)) for i, c in enumerate(columns)]
        for row in [list(columns), ["-" * w for w in widths], *cells]:
            print("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())
    if footer:
        print(f"\n{footer}")


# ----------------------------------------------------------- account and sync


def cmd_login(args, db):
    if not sys.stdin.isatty():
        raise Failure("Only the user can run 'login', in their own terminal, so that the token "
                      f"stays out of the chat:\n\n{login_steps()}")
    token = getpass.getpass("Discogs personal access token: ").strip()
    identity = Client(token).get("/oauth/identity")
    path = token_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600)
    path.chmod(0o600)
    path.write_text(token + "\n")
    print(f"Signed in as {identity['username']}. Token saved to {path}")


def cmd_status(args, db):
    synced = get_meta(db, "synced_at")
    print(f"Database: {db_path()}")
    print(f"Last sync: {synced or 'never'}")
    if synced:
        counts = db.execute(
            "SELECT (SELECT COUNT(*) FROM items) items, (SELECT COUNT(*) FROM wants) wants"
        ).fetchone()
        print(f"Collection: {counts['items']} items, wantlist: {counts['wants']}")
        names = [r["name"] for r in db.execute("SELECT name FROM folders ORDER BY folder_id")]
        print("Folders: " + ", ".join(names))
        for row in db.execute("SELECT * FROM fields ORDER BY field_id"):
            options = json.loads(row["options"] or "[]")
            print(f"Field: {row['name']}" + (f" ({' | '.join(options)})" if options else ""))
    print(f"Account: {connect(db)[1]} (token works)")


def connect(db):
    client = Client(load_token())
    username = client.get("/oauth/identity")["username"]
    known = get_meta(db, "username")
    if known and known != username:
        raise Failure(
            f"{db_path()} holds the collection of {known}, but the token belongs to {username}. "
            "Set DISCOGS_HOME to another folder to track a second account."
        )
    return client, username


def user_path(username):
    return "/users/" + urllib.parse.quote(username, safe="")


def read_all(client, path, key, id_name, **params):
    """Read a whole list by id. A short read must repeat exactly before it is believed,
    as rows can shift between pages when the collection changes during the read."""
    previous = None
    for _ in range(4):
        rows, total = client.pages(path, key, **params)
        rows = {row[id_name]: row for row in rows}
        if len(rows) == total:
            return rows
        if previous is not None and rows.keys() == previous:
            progress(f"Discogs reports {total} {key} but lists {len(rows)}. Using the list.")
            return rows
        previous = rows.keys()
    raise Failure("The collection keeps changing while it is being read. Run 'sync' again later.")


def read_account(client, username):
    """Read everything this tool can change, exactly as Discogs returns it."""
    base = user_path(username)
    return {
        "folders": client.get(f"{base}/collection/folders")["folders"],
        "fields": client.get(f"{base}/collection/fields")["fields"],
        # Oldest first, so a record added while this runs lands on the last page.
        "items": read_all(client, f"{base}/collection/folders/0/releases", "releases",
                          "instance_id", sort="added", sort_order="asc"),
        "wants": read_all(client, f"{base}/wants", "wants", "id"),
    }


def cmd_sync(args, db):
    client, username = connect(db)
    base = user_path(username)
    account = read_account(client, username)
    folders, fields = account["folders"], account["fields"]
    items, wants = account["items"], account["wants"]
    try:
        value = client.get(f"{base}/collection/value")
    except ApiError as error:
        progress(f"Collection value is not available ({error})")
        value = {}

    first = not get_meta(db, "synced_at")
    with db:
        before = item_states(db)
        old_wants = {r["release_id"] for r in db.execute("SELECT release_id FROM wants")}
        for table in ("folders", "fields", "items", "item_fields", "wants"):
            db.execute(f"DELETE FROM {table}")
        db.executemany(
            "INSERT INTO folders VALUES (?, ?)",
            [(f["id"], f["name"]) for f in folders if f["id"] != 0],
        )
        db.executemany(
            "INSERT INTO fields VALUES (?, ?, ?, ?)",
            [(f["id"], f["name"], f["type"], json.dumps(f.get("options") or [])) for f in fields],
        )
        for item in items.values():
            save_item(db, item)
        for want in wants.values():
            save_release(db, want["basic_information"])
            db.execute(
                "INSERT INTO wants VALUES (?, ?, ?, ?)",
                (want["id"], want.get("rating") or 0, want.get("notes"), want.get("date_added")),
            )
        if not first:
            counts = log_differences(db, before, item_states(db))
            for key in wants.keys() - old_wants:
                log_change(db, "sync", "want added", None, key, None, None)
            for key in old_wants - wants.keys():
                log_change(db, "sync", "want removed", None, key, None, None)
        releases = len({i["basic_information"]["id"] for i in items.values()})
        db.execute(
            "INSERT OR REPLACE INTO snapshots VALUES (?, ?, ?, ?, ?, ?, ?)",
            (now(), len(items), releases, len(wants),
             value.get("minimum"), value.get("median"), value.get("maximum")),
        )
        set_meta(db, "username", username)
        set_meta(db, "synced_at", now())

    print(f"Synced {len(items)} items ({releases} releases) and {len(wants)} wants for {username}.")
    if value:
        print(f"Discogs value: {value['minimum']} min, {value['median']} median, "
              f"{value['maximum']} max")
    if first:
        print("First sync, so this is the baseline for tracking changes.")
    else:
        print("Since last sync: {added} added, {removed} removed, {edited} edited.".format(**counts))


# -------------------------------------------------------------------- backups


def backup_dir(db):
    """The folder the user chose, or one next to the database."""
    chosen = get_meta(db, "backup_folder")
    if not chosen:
        return db_path().parent / "backups"
    if not Path(chosen).is_dir():
        # Never recreate it: a missing folder usually means a drive that is not connected.
        raise Failure(f"The backup folder {chosen} is not available. Reconnect it, or choose "
                      "another with 'backup --folder PATH'.")
    return Path(chosen)


def save_backup(client, username, db, reason, account=None):
    """Back up the collection and wantlist, reading them from Discogs unless given."""
    backup_dir(db)
    if account is None:
        progress("Backing up the collection and wantlist first")
        account = read_account(client, username)
    items, wants = list(account["items"].values()), list(account["wants"].values())
    return write_backup(client, username, db, reason, f"{len(items)} items and {len(wants)} wants", {
        "folders": account["folders"], "fields": account["fields"],
        "items": items, "wants": wants})


def write_backup(client, username, db, reason, summary, content):
    """Write a new file, check it, and only then allow changes."""
    folder = backup_dir(db)
    data = {"version": 1, "username": username, "made_at": now(), "reason": reason, **content}
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = folder / f"{stamp}.json.gz"
    partial = folder / f"{stamp}.partial"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with gzip.open(partial, "wt", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        partial.replace(path)
        if load_backup(path, db) != data:
            raise Failure(f"The backup {path} does not read back correctly. Nothing was changed.")
    except OSError as error:
        raise Failure(f"Could not write a backup, so nothing was changed: {error}") from None
    client.backup_made = True
    print(f"Backup of {summary}: {path}")
    return path


def load_backup(name, db):
    path = Path(name).expanduser()
    if not path.exists() and path.name == str(name):
        path = backup_dir(db) / path.name
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, EOFError, ValueError) as error:
        raise Failure(f"Cannot read backup {path}: {error}") from None
    if data.get("version") != 1:
        raise Failure(f"{path} is not a backup this version can read")
    return data


def cmd_backup(args, db):
    if args.folder:
        folder = Path(args.folder).expanduser().resolve()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise Failure(f"Cannot use {folder}: {error}") from None
        with db:
            set_meta(db, "backup_folder", str(folder))
        print(f"Backups now go to {folder}. Earlier ones stay where they are.")
    elif args.list:
        rows = []
        for path in sorted(backup_dir(db).glob("*.json.gz"), reverse=True):
            data = load_backup(path, db)
            rows.append({"file": path.name, "made_at": data["made_at"],
                         "items": len(data.get("items", [])), "wants": len(data.get("wants", [])),
                         "listings": len(data.get("listings", [])), "before": data["reason"]})
        emit(args, rows, ["file", "made_at", "items", "wants", "listings", "before"],
             str(backup_dir(db)))
        return
    client, username = connect(db)
    save_backup(client, username, db, "requested")


def field_values(item):
    return {n["field_id"]: n["value"] for n in item.get("notes") or [] if n.get("value")}


def plan_restore(db, backup, account, only):
    """Work out what has to change for Discogs to match the backup again."""
    live_folders = {f["id"]: f["name"] for f in account["folders"]}
    old_folders = {f["id"]: f["name"] for f in backup["folders"]}
    field_names = {f["id"]: f["name"] for f in account["fields"]}
    replaced = {r["old_instance"]: r["new_instance"] for r in db.execute("SELECT * FROM restored")}
    steps, lines, used_folders = {"folders": [], "items": [], "wants": []}, [], set()

    for old in backup["items"]:
        if only and old["instance_id"] not in only:
            continue
        info = old["basic_information"]
        name = f"{artist_credit(info.get('artists'))} - {info['title']}"
        folder = old["folder_id"]
        live = account["items"].get(old["instance_id"])
        current = replaced.get(old["instance_id"])
        while live is None and current is not None:
            live, current = account["items"].get(current), replaced.get(current)
        if live is None:
            steps["items"].append((old, None))
            lines.append(f"ADD BACK {name} to {old_folders.get(folder, folder)}")
            used_folders.add(folder)
            continue
        changes = []
        target = folder
        if folder not in live_folders:
            target = next((k for k, v in live_folders.items()
                           if v == old_folders.get(folder)), folder)
        if live["folder_id"] != target:
            changes.append(f"folder {live_folders.get(live['folder_id'])} -> "
                           f"{old_folders.get(folder, folder)}")
            used_folders.add(folder)
        if (live.get("rating") or 0) != (old.get("rating") or 0):
            changes.append(f"rating {live.get('rating') or 0} -> {old.get('rating') or 0}")
        was, is_now = field_values(old), field_values(live)
        for key in sorted(was.keys() | is_now.keys()):
            if was.get(key, "") != is_now.get(key, ""):
                changes.append(f"{field_names.get(key, key)} '{is_now.get(key, '')}' -> "
                               f"'{was.get(key, '')}'")
        if changes:
            steps["items"].append((old, live))
            lines.append(f"[{live['instance_id']}] {name}: {', '.join(changes)}")

    for key, name in old_folders.items():
        if key in live_folders:
            if live_folders[key] != name and not only:
                steps["folders"].append(("rename", key, name))
                lines.append(f"Rename folder '{live_folders[key]}' to '{name}'")
        elif name not in live_folders.values() and (key in used_folders or not only):
            steps["folders"].append(("create", key, name))
            lines.append(f"Create folder '{name}'")
    if not only:
        for old in backup["wants"]:
            live = account["wants"].get(old["id"])
            state = (old.get("notes") or "", old.get("rating") or 0)
            if live and state == (live.get("notes") or "", live.get("rating") or 0):
                continue
            steps["wants"].append((old, live))
            info = old["basic_information"]
            lines.append(f"{'Reset' if live else 'ADD BACK'} on wantlist: "
                         f"{artist_credit(info.get('artists'))} - {info['title']}")
    return steps, lines


def cmd_restore(args, db):
    backup = load_backup(args.file, db)
    if "orders" in backup:
        raise Failure("That is only a record of orders. Changes to orders can't be undone.")
    if "items" not in backup:
        raise Failure("That backup holds listings for sale. Use 'seller.py restore' for it.")
    client, username = connect(db)
    if backup["username"] != username:
        raise Failure(f"That backup is of {backup['username']}, not {username}")
    only = set(read_ids(args.ids)) if args.ids else None
    if only:
        missing = only - {i["instance_id"] for i in backup["items"]}
        if missing:
            raise Failure(f"Not in that backup: {', '.join(map(str, sorted(missing)))}")
    account = read_account(client, username)
    steps, lines = plan_restore(db, backup, account, only)
    if not lines:
        print("Discogs already matches that backup.")
        return
    if not confirm(args, lines):
        print("Records added since the backup are left alone. Records added back get a new "
              "date added.")
        return
    save_backup(client, username, db, f"restore {Path(args.file).name}", account)
    base = f"{user_path(username)}/collection"
    folders = {f["name"]: f["id"] for f in account["folders"]}
    folder_ids = {f["id"]: f["id"] for f in account["folders"]}
    for action, key, name in steps["folders"]:
        if action == "rename":
            client.request("POST", f"{base}/folders/{key}", body={"name": name})
        else:
            folders[name] = client.request("POST", f"{base}/folders", body={"name": name})["id"]
    for folder in backup["folders"]:
        folder_ids.setdefault(folder["id"], folders.get(folder["name"]))

    for old, live in steps["items"]:
        release_id, target = old["basic_information"]["id"], folder_ids[old["folder_id"]]
        if live is None:
            created = client.request("POST", f"{base}/folders/{target}/releases/{release_id}")
            live = {"instance_id": created["instance_id"], "folder_id": target}
            # Remembered at once, so repeating an interrupted restore adds nothing twice.
            with db:
                db.execute("INSERT OR REPLACE INTO restored VALUES (?, ?)",
                           (old["instance_id"], live["instance_id"]))
        path = f"releases/{release_id}/instances/{live['instance_id']}"
        if live["folder_id"] != target:
            client.request("POST", f"{base}/folders/{live['folder_id']}/{path}",
                           body={"folder_id": target})
        rating = old.get("rating") or 0
        if (live.get("rating") or 0) != rating:
            set_rating(client, username, f"{base}/folders/{target}/{path}", release_id, rating)
        was, is_now = field_values(old), field_values(live)
        for key in was.keys() | is_now.keys():
            if was.get(key, "") != is_now.get(key, ""):
                client.request("POST", f"{base}/folders/{target}/{path}/fields/{key}",
                               body={"value": was.get(key, "")})
    for old, live in steps["wants"]:
        client.request("POST" if live else "PUT", f"{user_path(username)}/wants/{old['id']}",
                       body={"notes": old.get("notes") or "", "rating": old.get("rating") or 0})
    print(f"Restored {len(lines)} change(s).")
    cmd_sync(args, db)


# ------------------------------------------------------------------ searching


def add_filters(parser):
    parser.add_argument("text", nargs="*", help="words in artist, title, label, catno or notes")
    for name in FACETS:
        parser.add_argument(f"--{name}", action="append", help=f"{name} contains this")
    parser.add_argument("--year", help="1977, 1970-1979, 1990- or -1965")
    parser.add_argument("--folder", help="exact folder name")
    parser.add_argument("--rating", help="0 is unrated; 4, 4-5 or 3-")
    parser.add_argument("--added", help="date range, such as 2026-01-01..2026-03-31 or 2026-01-01..")
    parser.add_argument("--field", action="append", metavar="NAME=TEXT",
                        help="custom field contains TEXT; NAME= finds empty ones")


def number_range(text, name):
    match = re.fullmatch(r"(\d*)(-?)(\d*)", text)
    if not match or text in ("", "-"):
        raise Failure(f"--{name} must look like 5, 3-5, 3- or -5")
    low, dash, high = match.groups()
    if not dash:
        high = low
    return int(low or 0), int(high or 9999)


def like(text):
    escaped = fold(text).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def build_filter(args, db, wants=False):
    """Turn the shared filter options into a WHERE clause over alias c (and its values)."""
    where, values = ["1=1"], []
    columns = ["artist", "title", "label", "catno", "notes"]
    haystack = " || ' ' || ".join(f"COALESCE(c.{x}, '')" for x in columns)
    for word in " ".join(args.text).split():
        where.append(f"fold({haystack}) LIKE ? ESCAPE '\\'")
        values.append(like(word))
    for kind in FACETS:
        for value in getattr(args, kind) or []:
            where.append(
                "EXISTS (SELECT 1 FROM facets z WHERE z.release_id = c.release_id"
                " AND z.kind = ? AND fold(z.value) LIKE ? ESCAPE '\\')"
            )
            values += [kind, like(value)]
    if args.year:
        where.append("c.year BETWEEN ? AND ?")
        values += number_range(args.year, "year")
    if args.rating:
        where.append("c.rating BETWEEN ? AND ?")
        values += number_range(args.rating, "rating")
    if args.added:
        start, dots, end = args.added.partition("..")
        where.append("substr(c.date_added, 1, 10) BETWEEN ? AND ?")
        values += [start, (end or "9999") if dots else start]
    if wants and (args.folder or args.field):
        raise Failure("--folder and --field apply to the collection, not the wantlist")
    if args.folder:
        where.append("c.folder = ?")
        values.append(find_folder(db, args.folder)["name"])
    for pair in args.field or []:
        name, equals, text = pair.partition("=")
        if not equals:
            raise Failure("--field needs NAME=TEXT")
        field = find_field(db, name)
        inner = ("SELECT 1 FROM item_fields v WHERE v.instance_id = c.instance_id"
                 " AND v.field_id = ?")
        values.append(field["field_id"])
        if text:
            where.append(f"EXISTS ({inner} AND fold(v.value) LIKE ? ESCAPE '\\')")
            values.append(like(text))
        else:
            where.append(f"NOT EXISTS ({inner})")
    return " AND ".join(where), values


def find_named(db, table, name):
    rows = db.execute(f"SELECT * FROM {table}").fetchall()
    for row in rows:
        if fold(row["name"]) == fold(name):
            return row
    options = ", ".join(r["name"] for r in rows)
    raise Failure(f"No {table[:-1]} named '{name}'. There is: {options}")


def find_folder(db, name):
    return find_named(db, "folders", name)


def find_field(db, name):
    return find_named(db, "fields", name)


SORTS = {
    "artist": "fold(c.artist), c.year, fold(c.title)",
    "title": "fold(c.title)",
    "year": "c.year, fold(c.artist)",
    "added": "c.date_added DESC",
    "rating": "c.rating DESC, fold(c.artist)",
    "random": "random()",
}
WANTS = """(SELECT w.release_id, r.master_id, r.artist, r.title, r.year, r.label, r.catno,
  r.format, w.rating, w.date_added, w.notes FROM wants w JOIN releases r USING (release_id))"""


def cmd_search(args, db):
    require_sync(db)
    where, values = build_filter(args, db, args.wants)
    source = WANTS if args.wants else "collection"
    rows = db.execute(
        f"SELECT * FROM {source} c WHERE {where} ORDER BY {SORTS[args.sort]}", values
    ).fetchall()
    if args.ids:
        print("\n".join(str(r["release_id" if args.wants else "instance_id"]) for r in rows))
        return
    shown = rows[: args.limit] if args.limit else rows
    if args.wants:
        columns = ["release_id", "artist", "title", "year", "format", "label", "notes"]
    else:
        columns = ["instance_id", "release_id", "artist", "title", "year", "format", "folder",
                   "media", "rating"]
    footer = f"{len(rows)} found"
    if len(shown) < len(rows):
        footer += f", showing {len(shown)} (use --limit 0 for all)"
    emit(args, shown, columns, footer)


def cmd_show(args, db):
    row = db.execute("SELECT * FROM details WHERE release_id = ?", (args.release_id,)).fetchone()
    if row and not args.refresh:
        data = json.loads(row["raw"])
    else:
        data = Client(load_token()).get(f"/releases/{args.release_id}")
        with db:
            db.execute("INSERT OR REPLACE INTO details VALUES (?, ?, ?)",
                       (args.release_id, now(), json.dumps(data)))
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=1))
        return
    print(f"{artist_credit(data.get('artists'))} - {data['title']}")
    print(f"Release {data['id']}, https://www.discogs.com/release/{data['id']}")
    labels = [f"{clean_name(x['name'])} {x.get('catno') or ''}".strip() for x in data["labels"]]
    community = data.get("community") or {}
    rating = community.get("rating") or {}
    facts = {
        "Released": f"{data.get('released') or data.get('year') or '?'}, {data.get('country') or '?'}",
        "Label": "; ".join(unique(labels)),
        "Format": format_text(data.get("formats")),
        "Genre": ", ".join((data.get("genres") or []) + (data.get("styles") or [])),
        "Community": f"{community.get('have')} have, {community.get('want')} want, "
                     f"rated {rating.get('average')} by {rating.get('count')}",
        "For sale": f"{data.get('num_for_sale') or 0}, from {data.get('lowest_price') or 'n/a'}",
    }
    for name, value in facts.items():
        print(f"{name}: {value}")
    copies = db.execute("SELECT * FROM collection WHERE release_id = ?", (args.release_id,))
    for copy in copies.fetchall():
        print(f"In collection: copy {copy['instance_id']} in {copy['folder']}, media "
              f"{copy['media'] or 'not graded'}, sleeve {copy['sleeve'] or 'not graded'}, "
              f"rating {copy['rating'] or 'none'}, added {(copy['date_added'] or '')[:10]}"
              + (f", notes: {copy['notes']}" if copy["notes"] else ""))
    if db.execute("SELECT 1 FROM wants WHERE release_id = ?", (args.release_id,)).fetchone():
        print("In wantlist")
    print("\nTracklist")
    for track in data.get("tracklist") or []:
        line = f"{track.get('position', ''):>4}  {track['title']}  {track.get('duration', '')}"
        print(line.rstrip())


def cmd_find(args, db):
    query = {k: getattr(args, k) for k in
             ("artist", "title", "label", "catno", "barcode", "year", "format", "country")}
    query["release_title"] = query.pop("title")
    if query["barcode"]:
        # Printed with spaces, but Discogs matches more records on the bare digits.
        query["barcode"] = re.sub(r"[\s-]", "", query["barcode"])
    if args.text:
        query["q"] = " ".join(args.text)
    if not any(query.values()):
        raise Failure("Give some words or a filter to look for")
    data = Client(load_token()).get(
        "/database/search", type=args.type, per_page=args.limit, page=1, **query)
    owned = {r[0] for r in db.execute("SELECT release_id FROM items")}
    owned_masters = {r[0] for r in db.execute(
        "SELECT master_id FROM items JOIN releases USING (release_id) WHERE master_id > 0")}
    wanted = {r[0] for r in db.execute("SELECT release_id FROM wants")}
    rows = []
    for hit in data["results"]:
        status = ""
        if hit["type"] == "release" and hit["id"] in owned:
            status = "own"
        elif hit["type"] == "release" and hit["id"] in wanted:
            status = "want"
        elif (hit.get("master_id") or (hit["type"] == "master" and hit["id"])) in owned_masters:
            status = "own another version"
        rows.append({
            "id": hit["id"], "type": hit["type"], "master_id": hit.get("master_id"), "title": hit["title"], "year": hit.get("year"),
            "country": hit.get("country"), "format": ", ".join(unique(hit.get("format") or [])),
            "label": (hit.get("label") or [""])[0], "catno": hit.get("catno"), "status": status,
        })
    emit(args, rows, ["id", "title", "year", "country", "format", "label", "catno", "status"],
         f"{data['pagination']['items']} matches on Discogs, showing {len(rows)}")


def album_key(artist, title):
    """The same album under other ids has the same artist and title, more or less."""
    artist = " ".join(clean_name(part.strip(" *")) for part in (artist or "").split(","))
    return " ".join(fold(artist).split()), " ".join(fold(title).split())


class Owned:
    """What the local copy says about a release, a master, or an artist and title."""

    def __init__(self, db):
        rows = db.execute("SELECT DISTINCT r.* FROM items JOIN releases r USING (release_id)")
        rows = rows.fetchall()
        self.releases = {r["release_id"] for r in rows}
        self.masters = {r["master_id"] for r in rows if r["master_id"]}
        self.albums = {album_key(r["artist"], r["title"]) for r in rows}
        wants = db.execute("SELECT w.release_id, r.master_id FROM wants w"
                           " LEFT JOIN releases r USING (release_id)").fetchall()
        self.wants = {r["release_id"] for r in wants}
        self.wanted_masters = {r["master_id"] for r in wants if r["master_id"]}

    def status(self, hit, kind="release"):
        user = (hit.get("stats") or {}).get("user") or {}
        if kind == "master":
            own, want = hit["id"] in self.masters, hit["id"] in self.wanted_masters
        else:
            own, want = hit["id"] in self.releases, hit["id"] in self.wants
        if own or user.get("in_collection"):
            return "own"
        if album_key(hit.get("artist"), hit.get("title")) in self.albums:
            return "own same title"
        return "want" if want or user.get("in_wantlist") else ""


def resolve(client, text, kind):
    """Turn a name into an id. Discogs numbers the others that share a name, as in 'Can (2)'."""
    if text.isdigit():
        return int(text)
    hits = client.get("/database/search", type=kind, q=text, per_page=50, page=1)["results"]
    same = [h for h in hits if fold(clean_name(h["title"])) == fold(clean_name(text))]
    exact = [h for h in same if fold(h["title"]) == fold(text)]
    if len(same) == 1:
        return same[0]["id"]
    if len(exact) == 1:
        if clean_name(text) == text:
            progress(f"{len(same) - 1} more on Discogs share the name {text}. If this is the wrong "
                     f"one, choose with 'find \"{text}\" --type {kind}' and pass the id.")
        return exact[0]["id"]
    if not hits:
        raise Failure(f"No {kind} called '{text}' on Discogs")
    choices = "\n".join(f"  {h['id']}  {h['title']}  https://www.discogs.com/{kind}/{h['id']}"
                        for h in (same or hits)[:15])
    raise Failure(f"Which {kind}? Run this again with one of these ids:\n{choices}")


def read_entries(client, path, most, stop=None, **params):
    """Read up to 'most' rows of a list that can be very long. Return them and the total."""
    rows, page = [], 1
    while True:
        data = client.get(path, page=page, per_page=PER_PAGE, **params)
        rows += data["releases"]
        paging = data["pagination"]
        done = page >= paging["pages"] or (stop and stop(data["releases"]))
        if done or len(rows) >= most:
            return rows, paging["items"], bool(done)
        progress(f"  {len(rows)} of {paging['items']}")
        page += 1


def cmd_discography(args, db):
    """List what an artist or label released, one row per album."""
    kind = args.command
    client = Client(load_token())
    source = client.get(f"/{kind}s/{resolve(client, args.name, kind)}")
    path, everything = f"/{kind}s/{source['id']}/releases", kind == "label" or args.all_roles
    # An artist's own records come first, then the ones they appear on or worked on.
    rows, total, complete = read_entries(
        client, path, args.read, sort="year", sort_order="asc",
        stop=None if everything else lambda page: any(r.get("role") != "Main" for r in page))
    low, high = number_range(args.year, "year") if args.year else (0, 9999)
    owned, albums = Owned(db), {}
    rank = ("own", "own same title", "want", "")
    for hit in rows:
        if not everything and hit.get("role") != "Main":
            continue
        is_master = hit.get("type") == "master"
        row = {
            "id": hit["id"], "type": hit.get("type") or "release", "artist": hit.get("artist"),
            "title": hit["title"], "year": hit.get("year") or None, "format": hit.get("format"),
            "catno": hit.get("catno"), "role": hit.get("role"), "entries": 1,
            "status": owned.status(hit, "master" if is_master else "release"),
        }
        known = albums.setdefault((*album_key(hit.get("artist"), hit["title"]), row["role"]), row)
        if known is row:
            continue
        known["entries"] += 1
        known["status"] = min(known["status"], row["status"], key=rank.index)
        if row["year"] and row["year"] < (known["year"] or 9999):
            known["year"] = row["year"]
        if is_master and known["type"] != "master":
            known.update(id=row["id"], type="master", format=None)
    found = [r for r in albums.values() if not args.year or low <= (r["year"] or -1) <= high]
    owning = sum(r["status"].startswith("own") for r in found)
    if args.missing:
        found = [r for r in found if not r["status"].startswith("own")]
    found.sort(key=lambda r: (r["year"] or 9999, fold(r["title"])))
    shown = found[: args.limit] if args.limit else found
    if args.json:
        print(json.dumps({"id": source["id"], "name": source["name"], "read": len(rows),
                          "listed_on_discogs": total, "complete": complete, "own": owning,
                          "albums": shown}, ensure_ascii=False, indent=1))
        return
    print(f"{source['name']}, https://www.discogs.com/{kind}/{source['id']}\n")
    columns = ["type", "id", "year", "artist", "title", "format", "entries", "status"]
    if kind == "label":
        columns.insert(6, "catno")
    if not everything:
        columns.remove("artist")
    emit(args, shown, columns, f"{len(found)} titles, showing {len(shown)}. You own {owning} of "
                               f"{len(found) + (owning if args.missing else 0)}.")
    if not complete:
        print(f"Only the first {len(rows)} of {total} entries were read, so more may be missing. "
              f"Read more with --read, or narrow it down with 'find --{kind} NAME --type master'.")


def cmd_versions(args, db):
    client, master_id = Client(load_token()), args.id
    if args.release:
        row = db.execute("SELECT master_id FROM releases WHERE release_id = ?",
                         (args.id,)).fetchone()
        master_id = (row and row["master_id"]) or client.get(
            f"/releases/{args.id}").get("master_id")
        if not master_id:
            raise Failure(f"Release {args.id} is the only version of this album on Discogs")
    master = client.get(f"/masters/{master_id}")
    data, _ = client.pages(f"/masters/{master_id}/versions", "versions", sort="released",
                           sort_order="asc", format=args.format, country=args.country,
                           label=args.label, released=args.year)
    owned = Owned(db)
    rows = [{
        "id": v["id"], "released": v.get("released"), "country": v.get("country"),
        "label": v.get("label"), "catno": v.get("catno"),
        "format": ", ".join(unique([*(v.get("major_formats") or []), v.get("format")])),
        "status": owned.status({**v, "title": None}),
    } for v in data]
    if args.owned:
        rows = [r for r in rows if r["status"] == "own"]
    shown = rows[: args.limit] if args.limit else rows
    if not args.json:
        print(f"{artist_credit(master.get('artists'))} - {master['title']} "
              f"({master.get('year') or '?'}), https://www.discogs.com/master/{master_id}\n")
    emit(args, shown, ["id", "released", "country", "label", "catno", "format", "status"],
         f"{len(rows)} versions, showing {len(shown)}")


# ------------------------------------------------------------------- analysis

GROUPS = {
    "decade": "CASE WHEN year > 0 THEN (year / 10 * 10) || 's' ELSE 'unknown' END",
    "year": "COALESCE(year, 'unknown')",
    "folder": "folder",
    "rating": "CASE WHEN rating > 0 THEN rating ELSE 'unrated' END",
    "media": "COALESCE(media, 'not graded')",
    "sleeve": "COALESCE(sleeve, 'not graded')",
    "added-year": "substr(date_added, 1, 4)",
    "added-month": "substr(date_added, 1, 7)",
}
ORDERED = ("decade", "year", "rating", "added-year", "added-month")


def group_counts(db, group, where, values):
    if group in FACETS:
        return db.execute(
            f"SELECT z.value AS name, COUNT(*) AS items FROM collection c JOIN facets z"
            f" ON z.release_id = c.release_id AND z.kind = ? WHERE {where}"
            f" GROUP BY z.value ORDER BY items DESC, name", [group, *values]).fetchall()
    order = "name" if group in ORDERED else "items DESC, name"
    return db.execute(
        f"SELECT CAST({GROUPS[group]} AS TEXT) AS name, COUNT(*) AS items FROM collection c"
        f" WHERE {where} GROUP BY 1 ORDER BY {order}", values).fetchall()


def cmd_stats(args, db):
    require_sync(db)
    where, values = build_filter(args, db)
    total = db.execute(f"SELECT COUNT(*) FROM collection c WHERE {where}", values).fetchone()[0]
    groups = args.by or ["decade", "genre", "style", "format", "artist", "label", "added-year"]
    result = {}
    for group in groups:
        rows = [dict(r) for r in group_counts(db, group, where, values)]
        for row in rows:
            row["percent"] = round(100 * row["items"] / total, 1) if total else 0
        limit = None if group in ORDERED or not args.limit else args.limit
        result[group] = rows[:limit]
    if args.json:
        print(json.dumps({"items": total, "groups": result}, ensure_ascii=False, indent=1))
        return
    print(f"{total} items")
    for group, rows in result.items():
        print(f"\nBy {group}")
        for row in rows:
            print(f"  {row['items']:>5}  {row['percent']:>5}%  {row['name']}")
    if any(g in FACETS for g in groups):
        print("\nA record can have several genres, styles, artists, labels and formats, "
              "so those percentages can add up to more than 100.")


def cmd_check(args, db):
    require_sync(db)
    copies = "c.instance_id, c.release_id, c.artist, c.title, c.year, c.format, c.folder, c.media"
    reports = {
        "duplicates": (
            "Same release more than once",
            f"SELECT {copies} FROM collection c WHERE c.release_id IN (SELECT release_id FROM items"
            " GROUP BY release_id HAVING COUNT(*) > 1) ORDER BY c.artist, c.release_id"),
        "versions": (
            "Different versions of the same album",
            f"SELECT {copies} FROM collection c WHERE c.master_id IN (SELECT master_id FROM items"
            " JOIN releases USING (release_id) WHERE master_id > 0 GROUP BY master_id"
            " HAVING COUNT(DISTINCT release_id) > 1) ORDER BY c.artist, c.master_id"),
        "ungraded": (
            "No media or sleeve condition",
            f"SELECT {copies} FROM collection c WHERE c.media IS NULL OR c.sleeve IS NULL"
            " ORDER BY c.artist"),
        "unrated": (
            "No rating",
            f"SELECT {copies} FROM collection c WHERE c.rating = 0 ORDER BY c.artist"),
        "uncategorized": (
            "Still in the Uncategorized folder",
            f"SELECT {copies} FROM collection c JOIN items i USING (instance_id)"
            f" WHERE i.folder_id = {UNCATEGORIZED} ORDER BY c.artist"),
        "wanted": (
            "On the wantlist but already owned",
            f"SELECT {copies} FROM collection c WHERE c.release_id IN"
            " (SELECT release_id FROM wants) ORDER BY c.artist"),
    }
    if not args.report:
        rows = [{"report": name, "items": len(db.execute(sql).fetchall()), "meaning": text}
                for name, (text, sql) in reports.items()]
        emit(args, rows, ["report", "items", "meaning"], "Run 'check REPORT' to list one.")
        return
    rows = db.execute(reports[args.report][1]).fetchall()
    emit(args, rows, ["instance_id", "release_id", "artist", "title", "year", "format", "folder",
                      "media"], f"{len(rows)} items: {reports[args.report][0].lower()}")


def fetch_price(client, db, release_id, currency=None):
    """Read and save today's marketplace prices for one release."""
    suggestions = {}
    if client.suggestions_work:
        try:
            suggestions = client.get(f"/marketplace/price_suggestions/{release_id}") or {}
        except ApiError as error:
            if error.status == 401:
                raise
            if "seller settings" in str(error):
                client.suggestions_work = False
                progress(f"No price suggestions by condition ({error}). They need seller settings "
                         "on Discogs. Using the lowest listed price only.")
    try:
        stats = client.get(f"/marketplace/stats/{release_id}", curr_abbr=currency) or {}
    except ApiError as error:
        if error.status != 404:
            raise
        stats = {}
    lowest = stats.get("lowest_price") or {}
    currency = lowest.get("currency") or currency or next(
        (s.get("currency") for s in suggestions.values()), None)
    with db:
        db.execute("INSERT OR REPLACE INTO prices VALUES (?, ?, ?, ?, ?, ?)",
                   (release_id, now()[:10], currency, lowest.get("value"),
                    stats.get("num_for_sale"), json.dumps(suggestions)))


def cmd_prices(args, db):
    require_sync(db)
    where, values = build_filter(args, db)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=args.max_age)).strftime("%Y-%m-%d")
    pending = [r[0] for r in db.execute(
        f"SELECT DISTINCT c.release_id FROM collection c WHERE {where} AND NOT EXISTS"
        " (SELECT 1 FROM prices p WHERE p.release_id = c.release_id AND p.fetched_at >= ?)"
        " ORDER BY c.release_id", [*values, cutoff])]
    batch = pending[: args.limit] if args.limit else pending
    progress(f"{len(pending)} releases need prices. Fetching {len(batch)}, "
             f"about {max(1, round(len(batch) * 2 / PER_MINUTE))} min.")
    client = Client(load_token())
    for index, release_id in enumerate(batch, 1):
        fetch_price(client, db, release_id)
        if index % 25 == 0:
            progress(f"  {index} of {len(batch)}")
    print(f"Saved prices for {len(batch)} releases. {len(pending) - len(batch)} still to fetch.")


def cmd_value(args, db):
    """Value each copy from its own condition, falling back to the lowest listing."""
    require_sync(db)
    where, values = build_filter(args, db)
    latest = {}
    for row in db.execute("SELECT * FROM prices ORDER BY fetched_at"):
        latest[row["release_id"]] = row
    rows, totals, missing = [], {}, 0
    for item in db.execute(f"SELECT * FROM collection c WHERE {where}", values):
        price = latest.get(item["release_id"])
        amount, basis, currency = None, "", None
        if price:
            currency = price["currency"]
            suggested = json.loads(price["suggestions"]).get(item["media"] or GRADES["VG+"])
            if suggested:
                amount, currency = suggested["value"], suggested["currency"]
                basis = item["media"] or "assumed VG+"
            elif price["lowest"] is not None:
                amount, basis = price["lowest"], "lowest listing"
        if amount is None:
            missing += 1
            continue
        totals[currency] = totals.get(currency, 0) + amount
        rows.append({
            "instance_id": item["instance_id"], "release_id": item["release_id"],
            "artist": item["artist"], "title": item["title"], "year": item["year"],
            "value": round(amount, 2), "currency": currency, "basis": basis,
            "for_sale": price["for_sale"], "priced": price["fetched_at"],
        })
    rows.sort(key=lambda r: r["value"], reverse=True)
    shown = rows[: args.limit] if args.limit else rows
    total = " + ".join(f"{v:,.2f} {c}" for c, v in totals.items()) or "nothing priced yet"
    footer = f"Estimate for {len(rows)} priced items: {total}."
    if missing:
        footer += f" {missing} items have no price: run 'prices' to fetch more."
    if args.json:
        print(json.dumps({"totals": totals, "unpriced": missing, "items": shown},
                         ensure_ascii=False, indent=1))
        return
    emit(args, shown, ["artist", "title", "year", "value", "currency", "basis", "for_sale"], footer)


def parse_offer(text):
    """Read RELEASE_ID:PRICE or RELEASE_ID:PRICE:GRADE."""
    release_id, _, rest = text.partition(":")
    price, _, grade = rest.partition(":")
    try:
        price = float(price)
    except ValueError:
        price = -1
    if not release_id.isdigit() or not 0 <= price < 1e9:
        raise Failure(f"'{text}' should look like 617727:25 or 617727:25:VG+")
    if grade and grade.upper() not in GRADES:
        raise Failure(f"Unknown grade '{grade}'. Use one of: {', '.join(GRADES)}")
    return int(release_id), price, GRADES[grade.upper()] if grade else None


def judge(price, suggested, lowest):
    """Compare an asking price with the best figure there is. Returns (verdict, percent).

    A suggestion is for the record's own grade, so it supports a firm verdict. The lowest
    listing may be a worn copy, so paying more than it is not a bad deal by itself.
    """
    if suggested:
        percent = round(100 * price / suggested)
        verdict = ("good price" if percent <= 75 else "fair price" if percent <= 110
                   else "a bit high" if percent <= 140 else "overpriced")
        return verdict, percent
    if lowest:
        percent = round(100 * price / lowest)
        verdict = ("good price" if percent <= 100 else "probably fair if clean" if percent <= 150
                   else "unclear, check past sales" if percent <= 250 else "looks high")
        return verdict, percent
    return "no price data", None


def cmd_deal(args, db):
    """Compare asking prices, such as shop price tags, with Discogs."""
    offers = [parse_offer(x) for x in args.offers]
    client, username = connect(db)
    currency = args.currency
    if not currency:
        currency = client.get(user_path(username)).get("curr_abbr") or "USD"
    synced = get_meta(db, "synced_at")
    suggestions_work, rows = True, []
    for release_id, price, grade in offers:
        data = client.get(f"/releases/{release_id}")
        # The release itself also has a lowest price, but without saying in which currency.
        stats = client.get(f"/marketplace/stats/{release_id}", curr_abbr=currency) or {}
        listing = stats.get("lowest_price") or {}
        lowest = listing.get("value") if listing.get("currency") == currency else None
        suggested = None
        if suggestions_work:
            try:
                found = client.get(f"/marketplace/price_suggestions/{release_id}") or {}
                match = found.get(grade or GRADES["VG+"]) or {}
                if match.get("currency") == currency:
                    suggested = round(match["value"], 2)
            except ApiError as error:
                if error.status == 401:
                    raise
                suggestions_work = "seller settings" not in str(error)
        verdict, percent = judge(price, suggested, lowest)
        owned = db.execute("SELECT COUNT(*) FROM items WHERE release_id = ?",
                           (release_id,)).fetchone()[0]
        versions = db.execute(
            "SELECT COUNT(*) FROM items JOIN releases USING (release_id) WHERE master_id = ?"
            " AND release_id != ?", (data.get("master_id") or -1, release_id)).fetchone()[0]
        wanted = db.execute("SELECT 1 FROM wants WHERE release_id = ?", (release_id,)).fetchone()
        if not synced:
            status = "not checked, run sync"
        else:
            status = ", ".join(filter(None, (
                f"own {owned}" if owned else "", "own another version" if versions else "",
                "on wantlist" if wanted else ""))) or "not owned"
        basis = "no listings or suggestions"
        if suggested:
            basis = f"suggested price for {grade or 'VG+ (assumed)'}"
        elif lowest:
            basis = "lowest listing, any condition"
        community = data.get("community") or {}
        rows.append({
            "release_id": release_id,
            "record": f"{artist_credit(data.get('artists'))} - {data['title']}",
            "pressing": " ".join(filter(None, (
                str(data.get("year") or ""), data.get("country"),
                (data.get("labels") or [{}])[0].get("catno")))),
            "asking": price, "suggested": suggested, "lowest": lowest,
            "for_sale": stats.get("num_for_sale") or 0, "currency": currency,
            "percent_of_basis": percent, "verdict": verdict, "basis": basis, "status": status,
            "have": community.get("have"), "want": community.get("want"),
            "page": f"https://www.discogs.com/release/{release_id}",
        })
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return
    for row in rows:
        print(f"{row['record']} ({row['pressing']}) [{row['release_id']}]")
        print(f"  {row['verdict'].upper()}: asking {row['asking']:.2f} {currency}"
              + (f", {row['percent_of_basis']}% of the {row['basis']}"
                 if row["percent_of_basis"] is not None else ""))
        print(f"  suggested {row['suggested'] or 'n/a'}, lowest listing {row['lowest'] or 'n/a'}, "
              f"{row['for_sale']} for sale, {row['have']} have, {row['want']} want")
        print(f"  {row['status']}. Past sale prices: {row['page']}")
    if not suggestions_work:
        print("\nDiscogs gives suggested prices by condition only after the seller settings are "
              "filled in, so these rest on the lowest listing, which may be a worn copy.")


def cmd_history(args, db):
    if args.value:
        rows = db.execute("SELECT * FROM snapshots ORDER BY taken_at").fetchall()
        emit(args, rows, ["taken_at", "items", "wants", "minimum", "median", "maximum"])
        return
    rows = db.execute(
        "SELECT * FROM changes WHERE at >= ? ORDER BY id DESC LIMIT ?",
        (args.since or "", args.limit or -1)).fetchall()
    emit(args, rows, ["at", "source", "kind", "title", "before", "after"])


def cmd_sql(args, db):
    """Run one read-only query, for questions the other commands do not cover."""
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
               sqlite3.SQLITE_RECURSIVE}
    db.set_authorizer(
        lambda action, *_: sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY)
    try:
        cursor = db.execute(args.query)
        rows = cursor.fetchall()
    except sqlite3.Error as error:
        raise Failure(f"Query failed: {error}") from None
    emit(args, rows, [c[0] for c in cursor.description], f"{len(rows)} rows")


def cmd_export(args, db):
    require_sync(db)
    fields = db.execute("SELECT * FROM fields ORDER BY field_id").fetchall()
    states = item_states(db)
    columns = ["instance_id", "release_id", "artist", "title", "year", "label", "catno", "format",
               "folder", "rating", "date_added"]
    path = Path(args.file).expanduser()
    if path.exists() and not args.force:
        raise Failure(f"{path} exists. Use --force to replace it.")
    rows = db.execute("SELECT * FROM collection c ORDER BY fold(artist), year").fetchall()
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns + [f["name"] for f in fields])
        for row in rows:
            state = states[row["instance_id"]]
            writer.writerow([row[c] for c in columns] + [state.get(f["name"], "") for f in fields])
    print(f"Wrote {len(rows)} items to {path}")


# -------------------------------------------------------------------- editing


def read_ids(values):
    words = []
    for value in values:
        words += sys.stdin.read().split() if value == "-" else [value]
    if not all(w.isdigit() for w in words):
        raise Failure("Ids must be numbers. Use 'search --ids' to get them.")
    if not words:
        raise Failure("No ids given")
    return unique(int(w) for w in words)


def select_items(db, ids):
    items = []
    for instance_id in ids:
        row = db.execute(
            "SELECT c.*, i.folder_id FROM collection c JOIN items i USING (instance_id)"
            " WHERE instance_id = ?", (instance_id,)).fetchone()
        if not row:
            raise Failure(f"No copy with instance id {instance_id} in the local collection. "
                          "Editing uses instance_id, not release_id.")
        items.append(row)
    return items


def confirm(args, plan):
    """Print the plan. Return True only when the user has approved it with --yes."""
    limit = getattr(args, "max", None)
    if limit and len(plan) > limit:
        raise Failure(f"This would change {len(plan)} items, over the limit of {limit}. "
                      f"Pass --max {len(plan)} if that is intended.")
    for line in plan:
        print(f"  {line}")
    if not args.yes:
        print(f"Nothing changed. This is a preview of {len(plan)} change(s): "
              "add --yes to apply.")
        return False
    return True


def describe(item):
    return f"[{item['instance_id']}] {item['artist']} - {item['title']} ({item['year'] or '?'})"


def live_item(client, base, item):
    """Read the copy from Discogs just before a write, as the local copy can be stale."""
    data = client.get(f"{base}/collection/releases/{item['release_id']}", per_page=PER_PAGE)
    for copy in data["releases"]:
        if copy["instance_id"] == item["instance_id"]:
            return copy
    raise Failure(f"{describe(item)} is no longer in the collection on Discogs. Run 'sync'.")


def is_stale(db, item, live):
    """True when the preview the user approved no longer matches Discogs."""
    if live["folder_id"] != item["folder_id"] or (live.get("rating") or 0) != item["rating"]:
        return True
    if "notes" not in live:
        return False
    local = {r["field_id"]: r["value"] for r in db.execute(
        "SELECT * FROM item_fields WHERE instance_id = ?", (item["instance_id"],))}
    return local != {n["field_id"]: n["value"] for n in live["notes"] or [] if n.get("value")}


def set_rating(client, username, item_path, release_id, rating):
    if rating:
        client.request("POST", item_path, body={"rating": rating})
    else:
        client.request("DELETE", f"/releases/{release_id}/rating/"
                                 f"{urllib.parse.quote(username, safe='')}")


def apply_edits(args, db, items, write):
    """Run write() for each copy, saving locally after each so an interruption loses nothing."""
    client, username = connect(db)
    base = user_path(username)
    save_backup(client, username, db, args.command)
    done = 0
    try:
        for item in items:
            live = live_item(client, base, item)
            if is_stale(db, item, live):
                raise Failure(f"{describe(item)} was edited on Discogs since the last sync. "
                              "Run 'sync' and preview again.")
            path = (f"{base}/collection/folders/{live['folder_id']}/releases/"
                    f"{item['release_id']}/instances/{item['instance_id']}")
            write(client, username, path, item, live)
            done += 1
    finally:
        print(f"Changed {done} of {len(items)} item(s) on Discogs.")


def cmd_move(args, db):
    folder = find_folder(db, args.folder)
    items = [i for i in select_items(db, read_ids(args.ids)) if i["folder_id"] != folder["folder_id"]]
    if not items:
        print(f"Already in {folder['name']}.")
        return
    if not confirm(args, [f"{describe(i)}: {i['folder']} -> {folder['name']}" for i in items]):
        return

    def write(client, username, path, item, live):
        client.request("POST", path, body={"folder_id": folder["folder_id"]})
        with db:
            db.execute("UPDATE items SET folder_id = ? WHERE instance_id = ?",
                       (folder["folder_id"], item["instance_id"]))
            log_change(db, "edit", "moved", item["instance_id"], item["release_id"],
                       {"folder": item["folder"]}, {"folder": folder["name"]})

    apply_edits(args, db, items, write)


def cmd_rate(args, db):
    items = select_items(db, read_ids(args.ids))
    if not confirm(args, [f"{describe(i)}: rating {i['rating']} -> {args.rating}" for i in items]):
        return

    def write(client, username, path, item, live):
        set_rating(client, username, path, item["release_id"], args.rating)
        with db:
            db.execute("UPDATE items SET rating = ? WHERE instance_id = ?",
                       (args.rating, item["instance_id"]))
            log_change(db, "edit", "rated", item["instance_id"], item["release_id"],
                       {"rating": item["rating"]}, {"rating": args.rating})

    apply_edits(args, db, items, write)


def field_choice(field, value):
    """Expand short grades and check the value against a dropdown's options."""
    options = json.loads(field["options"] or "[]")
    if not options or not value:
        return value
    value = GRADES.get(value.upper(), value)
    match = [o for o in options if fold(o) == fold(value)]
    if not match:
        raise Failure(f"{field['name']} must be one of: {', '.join(options)}")
    return match[0]


def cmd_set(args, db):
    field = find_field(db, args.field)
    value = field_choice(field, args.value)
    items = select_items(db, read_ids(args.ids))
    states = item_states(db)

    def current(item):
        return states[item["instance_id"]].get(field["name"], "")

    plan = [f"{describe(i)}: {field['name']} '{current(i)}' -> '{value}'" for i in items]
    if not confirm(args, plan):
        return

    def write(client, username, path, item, live):
        client.request("POST", f"{path}/fields/{field['field_id']}", body={"value": value})
        with db:
            db.execute("DELETE FROM item_fields WHERE instance_id = ? AND field_id = ?",
                       (item["instance_id"], field["field_id"]))
            if value:
                db.execute("INSERT INTO item_fields VALUES (?, ?, ?)",
                           (item["instance_id"], field["field_id"], value))
            log_change(db, "edit", "field set", item["instance_id"], item["release_id"],
                       {field["name"]: current(item)}, {field["name"]: value})

    apply_edits(args, db, items, write)


def cmd_remove(args, db):
    items = select_items(db, read_ids(args.ids))
    plan = [f"REMOVE {describe(i)} from {i['folder']}" for i in items]
    if not confirm(args, plan):
        print("Removing a copy also deletes its rating, condition, notes and date added.")
        return
    states = item_states(db)

    def write(client, username, path, item, live):
        client.request("DELETE", path)
        with db:
            log_change(db, "edit", "removed", item["instance_id"], item["release_id"],
                       states[item["instance_id"]], None)
            db.execute("DELETE FROM items WHERE instance_id = ?", (item["instance_id"],))
            db.execute("DELETE FROM item_fields WHERE instance_id = ?", (item["instance_id"],))

    apply_edits(args, db, items, write)


def cmd_add(args, db):
    require_sync(db)
    folder = find_folder(db, args.folder)
    values = []
    for name, value in (("Media Condition", args.media), ("Sleeve Condition", args.sleeve),
                        ("Notes", args.notes)):
        if value:
            field = find_field(db, name)
            values.append((field, field_choice(field, value)))
    extra = "".join(f", {field['name']} '{value}'" for field, value in values)
    client, username = connect(db)
    release_ids = read_ids(args.release_ids)
    releases, plan = [], []
    for release_id in release_ids:
        data = client.get(f"/releases/{release_id}")
        releases.append(data)
        owned = db.execute("SELECT COUNT(*) FROM items WHERE release_id = ?",
                           (release_id,)).fetchone()[0]
        plan.append(f"ADD {artist_credit(data['artists'])} - {data['title']} "
                    f"({data.get('year') or '?'}, {format_text(data.get('formats'))}) to "
                    f"{folder['name']}{extra}" + (f", you already have {owned}" if owned else ""))
    if not confirm(args, plan):
        return
    save_backup(client, username, db, "add")
    base = user_path(username)
    for data in releases:
        created = client.request(
            "POST", f"{base}/collection/folders/{folder['folder_id']}/releases/{data['id']}")
        instance_id = created["instance_id"]
        with db:
            save_item(db, {"instance_id": instance_id, "folder_id": folder["folder_id"],
                           "rating": 0, "date_added": now(), "basic_information": data})
            log_change(db, "edit", "added", instance_id, data["id"], None,
                       {"folder": folder["name"]})
        print(f"Added {data['title']} as copy {instance_id}.")
        path = (f"{base}/collection/folders/{folder['folder_id']}/releases/{data['id']}"
                f"/instances/{instance_id}")
        for field, value in values:
            client.request("POST", f"{path}/fields/{field['field_id']}", body={"value": value})
            with db:
                db.execute("INSERT OR REPLACE INTO item_fields VALUES (?, ?, ?)",
                           (instance_id, field["field_id"], value))
                log_change(db, "edit", "field set", instance_id, data["id"],
                           {field["name"]: ""}, {field["name"]: value})


def cmd_want(args, db):
    require_sync(db)
    release_ids = read_ids(args.release_ids)
    client, username = connect(db)
    base = user_path(username)
    if args.action == "remove":
        if not confirm(args, [f"REMOVE from wantlist: {release_title(db, r)}" for r in release_ids]):
            return
        save_backup(client, username, db, "want remove")
        for release_id in release_ids:
            client.request("DELETE", f"{base}/wants/{release_id}")
            with db:
                db.execute("DELETE FROM wants WHERE release_id = ?", (release_id,))
                log_change(db, "edit", "want removed", None, release_id, None, None)
        print(f"Removed {len(release_ids)} from the wantlist.")
        return
    releases = [client.get(f"/releases/{r}") for r in release_ids]
    plan = [f"ADD to wantlist: {artist_credit(d['artists'])} - {d['title']} "
            f"({d.get('year') or '?'}, {format_text(d.get('formats'))})" for d in releases]
    if not confirm(args, plan):
        return
    save_backup(client, username, db, "want add")
    for data in releases:
        body = {"notes": args.notes} if args.notes else None
        client.request("PUT", f"{base}/wants/{data['id']}", body=body)
        with db:
            save_release(db, data)
            db.execute("INSERT OR REPLACE INTO wants VALUES (?, 0, ?, ?)",
                       (data["id"], args.notes, now()))
            log_change(db, "edit", "want added", None, data["id"], None, None)
    print(f"Added {len(releases)} to the wantlist.")


def cmd_folder(args, db):
    require_sync(db)
    if args.action == "create":
        plan = f"Create folder '{args.name}'"
    else:
        folder = find_folder(db, args.name)
        if folder["folder_id"] == UNCATEGORIZED:
            raise Failure("Discogs does not allow changing the Uncategorized folder")
        count = db.execute("SELECT COUNT(*) FROM items WHERE folder_id = ?",
                           (folder["folder_id"],)).fetchone()[0]
        if args.action == "rename":
            if not args.new_name:
                raise Failure("Give the new name: folder rename OLD NEW")
            plan = f"Rename folder '{folder['name']}' to '{args.new_name}' ({count} items)"
        else:
            if count:
                raise Failure(f"'{folder['name']}' holds {count} items. Move them out first.")
            plan = f"DELETE empty folder '{folder['name']}'"
    if not confirm(args, [plan]):
        return
    client, username = connect(db)
    save_backup(client, username, db, f"folder {args.action}")
    base = f"{user_path(username)}/collection/folders"
    if args.action == "create":
        created = client.request("POST", base, body={"name": args.name})
        with db:
            db.execute("INSERT INTO folders VALUES (?, ?)", (created["id"], created["name"]))
    elif args.action == "rename":
        client.request("POST", f"{base}/{folder['folder_id']}", body={"name": args.new_name})
        with db:
            db.execute("UPDATE folders SET name = ? WHERE folder_id = ?",
                       (args.new_name, folder["folder_id"]))
    else:
        client.request("DELETE", f"{base}/{folder['folder_id']}")
        with db:
            db.execute("DELETE FROM folders WHERE folder_id = ?", (folder["folder_id"],))
    print("Done.")


# --------------------------------------------------------------- command line


def build_parser():
    parser = argparse.ArgumentParser(prog="discogs.py", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, function, text, limit=None, output=False):
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(function=function)
        if limit is not None:
            sub.add_argument("--limit", type=int, default=limit, help=f"default {limit}, 0 for all")
        if output:
            sub.add_argument("--json", action="store_true")
        return sub

    def edit(sub, limit=50):
        sub.add_argument("--yes", action="store_true", help="apply it; without this, only preview")
        sub.add_argument("--max", type=int, default=limit, help=f"refuse more items ({limit})")

    command("login", cmd_login, "Save a token, typed into a hidden prompt")
    command("status", cmd_status, "Show the account, last sync, folders and custom fields")
    command("sync", cmd_sync, "Copy the collection and wantlist from Discogs, and log changes")

    sub = command("backup", cmd_backup, "Save a full backup now, or list them", output=True)
    sub.add_argument("--list", action="store_true", help="list the saved backups")
    sub.add_argument("--folder", help="keep backups in this folder from now on, and make one there")

    sub = command("search", cmd_search, "Search the collection or wantlist", 50, True)
    add_filters(sub)
    sub.add_argument("--wants", action="store_true", help="search the wantlist instead")
    sub.add_argument("--sort", choices=SORTS, default="artist")
    sub.add_argument("--ids", action="store_true", help="print only ids, to pipe into an edit")

    sub = command("show", cmd_show, "Show one release with its tracklist", output=True)
    sub.add_argument("release_id", type=int)
    sub.add_argument("--refresh", action="store_true", help="fetch it again")

    sub = command("find", cmd_find, "Search the whole Discogs database", 15, True)
    sub.add_argument("text", nargs="*")
    for name in ("artist", "title", "label", "catno", "barcode", "year", "format", "country"):
        sub.add_argument(f"--{name}")
    sub.add_argument("--type", choices=["release", "master", "artist", "label"],
                     default="release")

    for name, text in (("artist", "List an artist's records and mark what you own"),
                       ("label", "List a label's records and mark what you own")):
        sub = command(name, cmd_discography, text, 50, True)
        sub.add_argument("name", help=f"name or id of the {name}")
        sub.add_argument("--missing", action="store_true", help="leave out what you own")
        sub.add_argument("--year", help="1977, 1970-1979, 1990- or -1965")
        sub.add_argument("--read", type=int, default=2000,
                         help="most entries to read from Discogs, 100 per request (2000)")
        if name == "artist":
            sub.add_argument("--all-roles", action="store_true",
                             help="include records they only appear on or worked on")

    sub = command("versions", cmd_versions, "List every pressing of an album", 50, True)
    sub.add_argument("id", type=int, help="master id, or a release id with --release")
    sub.add_argument("--release", action="store_true", help="the id is of any one pressing")
    sub.add_argument("--owned", action="store_true", help="only the ones you own")
    for name in ("format", "country", "label", "year"):
        sub.add_argument(f"--{name}", help="exactly as Discogs writes it")

    sub = command("stats", cmd_stats, "Count items by decade, genre, label and more", 10, True)
    add_filters(sub)
    sub.add_argument("--by", action="append", choices=[*GROUPS, *FACETS])

    sub = command("check", cmd_check, "Find duplicates, ungraded or unfiled items", output=True)
    sub.add_argument("report", nargs="?", choices=[
        "duplicates", "versions", "ungraded", "unrated", "uncategorized", "wanted"])

    sub = command("prices", cmd_prices, "Fetch marketplace prices, two requests per release", 100)
    add_filters(sub)
    sub.add_argument("--max-age", type=int, default=30, help="days before refetching (30)")

    sub = command("value", cmd_value, "Estimate value per copy from fetched prices", 25, True)
    add_filters(sub)

    sub = command("deal", cmd_deal, "Compare asking prices with Discogs", output=True)
    sub.add_argument("offers", nargs="+", metavar="RELEASE_ID:PRICE[:GRADE]")
    sub.add_argument("--currency", type=str.upper,
                     help="currency of the prices, such as EUR; default is the account's")

    sub = command("history", cmd_history, "Show logged changes, or value over time", 50, True)
    sub.add_argument("--since", help="date, such as 2026-01-31")
    sub.add_argument("--value", action="store_true", help="size and value at each sync")

    sub = command("sql", cmd_sql, "Run a read-only SQL query on the local copy", output=True)
    sub.add_argument("query")

    sub = command("export", cmd_export, "Write the collection to a CSV file")
    sub.add_argument("file")
    sub.add_argument("--force", action="store_true", help="replace an existing file")

    sub = command("add", cmd_add, "Add releases to the collection")
    sub.add_argument("release_ids", nargs="+")
    sub.add_argument("--folder", default="Uncategorized")
    sub.add_argument("--media", help="media grade, such as VG+")
    sub.add_argument("--sleeve", help="sleeve grade, such as VG")
    sub.add_argument("--notes")
    edit(sub)
    sub = command("move", cmd_move, "Move copies to a folder")
    sub.add_argument("folder")
    sub.add_argument("ids", nargs="+", help="instance ids, or - to read them from stdin")
    edit(sub)
    sub = command("rate", cmd_rate, "Rate copies 1 to 5, or 0 to clear")
    sub.add_argument("rating", type=int, choices=range(6))
    sub.add_argument("ids", nargs="+", help="instance ids, or - to read them from stdin")
    edit(sub)
    sub = command("set", cmd_set, "Set a condition, notes or custom field")
    sub.add_argument("field")
    sub.add_argument("value", help="grades can be short, such as VG+; use '' to clear")
    sub.add_argument("ids", nargs="+", help="instance ids, or - to read them from stdin")
    edit(sub)
    sub = command("remove", cmd_remove, "Remove copies from the collection")
    sub.add_argument("ids", nargs="+", help="instance ids, or - to read them from stdin")
    edit(sub, 10)
    sub = command("restore", cmd_restore, "Put Discogs back to how a backup has it")
    sub.add_argument("file", help="a file name from 'backup --list'")
    sub.add_argument("ids", nargs="*", help="only these instance ids, as they are in the backup")
    edit(sub)
    sub = command("want", cmd_want, "Add to or remove from the wantlist")
    sub.add_argument("action", choices=["add", "remove"])
    sub.add_argument("release_ids", nargs="+")
    sub.add_argument("--notes")
    edit(sub)
    sub = command("folder", cmd_folder, "Create, rename or delete a folder")
    sub.add_argument("action", choices=["create", "rename", "delete"])
    sub.add_argument("name")
    sub.add_argument("new_name", nargs="?")
    sub.add_argument("--yes", action="store_true", help="apply it; without this, only preview")
    return parser


def main(parser):
    args = parser.parse_args()
    try:
        run_command(args)
    except Failure as error:
        sys.exit(f"Error: {error}")
    except sqlite3.OperationalError as error:
        if not os.access(db_path().parent, os.W_OK):
            sys.exit(f"Error: can't write to {db_path().parent}. {SANDBOX_HINT}.")
        sys.exit(f"Error: local database {db_path()}: {error}. If this was an edit, the last "
                 "change may be on Discogs but not in the local copy. Run 'sync' to catch up.")
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except KeyboardInterrupt:
        sys.exit("Stopped.")


if __name__ == "__main__":
    main(build_parser())
