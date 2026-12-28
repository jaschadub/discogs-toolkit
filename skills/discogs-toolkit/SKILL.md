---
name: discogs-toolkit
description: Track, search, edit and analyze the user's Discogs record collection and wantlist. Use for questions about records, vinyl, CDs or tapes they own or want, such as "do I own this", "what should I play", "how many jazz LPs do I have", "what is my collection worth" or "what changed", for photos of record covers, labels, barcodes or price tags, for checking whether a price in a shop is good while digging, for listing records for sale, pricing them or checking the prices of a seller's inventory, for Discogs orders and messages to buyers, for what is missing by an artist or on a label, and for adding, removing, moving, rating, grading or annotating records on Discogs.
license: MIT
compatibility: Needs Python 3.9 or later and network access to api.discogs.com.
---

# Discogs toolkit

Everything runs through one script that needs only Python 3.9 or later:

```
python3 scripts/discogs.py COMMAND
```

The path is relative to the folder that holds this file. Use the full path when you run it from anywhere else. Below, `discogs` stands for the full command. Run `discogs COMMAND --help` for every option.

The script keeps a copy of the collection in a local SQLite database. Searching and analysis read that copy and cost no API requests. Discogs allows 60 requests a minute. The scripts stay under that together, even when two commands run at once, so a long run may pause for up to a minute: let it finish. Never call the API by another route, and don't loop over `show`, `find` or release pages for a whole collection.

## Start

1. Run `discogs status`. It shows the account, the last sync, and the folder and field names to use in other commands.
2. If there is no token, the script prints the steps for the user. Pass on all of them, not a summary: the link to create a token, and the full login command with its real path in a code block, ready to copy. In a cloud session, give the steps in [references/setup.md](references/setup.md) instead. Say you'll answer their question once they've done it, and then answer it without being asked again. Never ask the user to paste the token into the chat.
3. Run `discogs sync` if it has never run, if the last sync is over a day old, or if the user has changed something on the Discogs site. It takes one request per 100 records.

The scripts need to reach api.discogs.com and to write to their data folder in the home folder. If a sandbox blocks either, ask the user to approve running the command outside it, or see "In a sandbox" in [references/setup.md](references/setup.md).

## Look things up

| The user wants | Command |
| :- | :- |
| Records they own | `search miles davis --format vinyl --year 1955-1965` |
| Records by custom field | `search --field "Media Condition=VG+"`, or `--field "Notes="` for empty ones |
| Recent additions | `search --sort added --limit 20` |
| Something to play | `search --genre jazz --sort random --limit 3` |
| Their wantlist | `search --wants` |
| Tracklist and details | `show RELEASE_ID` |
| What they're missing by an artist or on a label | `artist "Bobbi Humphrey" --missing`, `label "Flying Dutchman" --missing --year 1969-1975` |
| Every pressing of an album | `versions MASTER_ID`, or `versions RELEASE_ID --release`, with `--format Vinyl --country US` |
| A record they may not own | `find --artist "Can" --title "Tago Mago"`, or `--barcode`, `--catno` |

`find` searches all of Discogs and marks what the user already owns, wants, or owns in another version. "Do I own this" needs `search` first. If it finds nothing, try fewer words before you say no.

`artist` and `label` list one row per album. Their `status` is `own`, `own same title` (another entry with the same artist and title, which can also be a single named after the album), `want` or empty. If other artists share the name, it says so: check that it picked the right one. Big labels have hundreds of thousands of entries and only the first 2,000 are read, so for those use `find --label NAME --type master --year 1972`, and say when a list is incomplete. An artist's list also includes singles, promos and unofficial releases, so pick out what the user cares about instead of calling all of it missing.

## Photos and shop prices

When the user sends photos of records, or asks whether a price is good, read [references/photos.md](references/photos.md) first. In short: read the text in the photo, `find` the pressing by barcode or catalog number, then either preview an `add`, or compare the price with `deal RELEASE_ID:PRICE[:GRADE] ...`. In a shop, answer in two or three lines per record.

## Selling

When the user wants to sell records, price them for sale, review their Discogs listings, or handle orders and buyers, read [references/selling.md](references/selling.md) first. It uses a second script, `scripts/seller.py`. New listings are drafts, and putting them on sale needs its own approval. The exception is `bulk-upload add`, which puts a whole file on sale at once. Changing an order or messaging a buyer can't be undone, so each one needs approval of the exact text.

## Analyze

- `stats` counts by decade, genre, style, format, artist, label and year added. Choose with `--by`, which repeats. All search filters work here too: `stats --genre jazz --by label`.
- `check` lists duplicates, other versions of the same album, ungraded, unrated and unfiled records, and wants already owned.
- `history` shows what was added, removed or edited. `history --value` shows size and value at each sync.
- `prices` fetches marketplace prices at two requests per release, 100 releases per run by default. It resumes where it stopped. Tell the user how long a full run takes before you start one. `value` then ranks records by estimated value.
- `sql "SELECT ..."` answers anything else. It is read-only. The main view is `collection` (instance_id, release_id, master_id, artist, title, year, label, catno, format, folder, rating, date_added, media, sleeve, notes). Genres and styles are in `facets` (release_id, kind, value).
- `export FILE.csv` writes the whole collection.

Add `--json` when you will compute or chart from the result.

Describe values as estimates. `value` uses the Discogs price suggestion for each copy's own condition. Copies with no grade are assumed VG+, and the `basis` column says so. The minimum, median and maximum from `sync` are Discogs' own figures, so the two will differ.

## Edit

These change the user's real Discogs account:

| Change | Command |
| :- | :- |
| Add a release | `add RELEASE_ID --folder "Jazz" --media VG+ --sleeve VG` |
| Move copies | `move "Jazz" INSTANCE_ID ...` |
| Rate, 0 to clear | `rate 5 INSTANCE_ID ...` |
| Grade, note or custom field | `set "Media Condition" VG+ INSTANCE_ID ...` |
| Remove copies | `remove INSTANCE_ID ...` |
| Wantlist | `want add RELEASE_ID`, `want remove RELEASE_ID` |
| Folders | `folder create NAME`, `folder rename OLD NEW`, `folder delete NAME` |

1. Run the command without `--yes`. It prints what would change and changes nothing.
2. Show the user that preview, and wait for their approval. A specific request, such as "rate this one 5", is approval if the preview matches exactly one record they clearly meant. Removals and changes to more than one record always need a yes to the preview.
3. Run the same command with `--yes`. It saves a full backup of the collection and wantlist first, and changes nothing if the backup fails. There is no way to skip it, and never edit Discogs by any other route.
4. Tell the user where the backup is, and offer them a copy of the file.

The first time a user edits, ask where they want backups kept, unless they have already said. `backup --folder PATH` makes one there and uses that folder from then on. The default is a `backups` folder next to the database. In a cloud session, that must be storage that outlives the session.

Edits take an `instance_id`, which is one physical copy. `add`, `want`, `show` and `find` use a `release_id`, which is one pressing. When the user names an album, confirm the pressing (country, year, catalog number) before adding it.

For a bulk edit, pipe ids in: `discogs search --genre jazz --ids | discogs move "Jazz" -`. Edits stop above 50 records, and removals above 10, unless `--max` is raised. Raise it only after the user has approved that number.

## Back up and undo

- `backup` saves one now, and `backup --list` lists them with the command each one came before.
- `restore FILE` previews what would put Discogs back to how that backup has it, and `--yes` applies it. Add instance ids to restore only those copies. Records added since the backup are left alone.
- Removing a copy deletes its rating, grading, notes and date added on Discogs. `restore` adds it back with everything except the date added.
- To undo a recent edit, restore the backup made just before it. Later edits are undone too, so give the instance ids when only some should go back.
- `export FILE.csv` is a readable copy for a spreadsheet, but cannot be restored.

If an edit stops partway, the finished ones are saved. Run `sync`, then repeat the command for the rest.
