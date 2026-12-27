# Usage

This page covers your collection. For listings and orders, see [Selling](selling.md).

Ask your assistant for what you want, and it picks the command. You can also run the script yourself:

```
python3 skills/discogs-toolkit/scripts/discogs.py COMMAND
```

Add `--help` after any command to see all of its options.

## Commands that only read

| Command | What it does |
| :- | :- |
| `login` | Save your token, typed into a hidden prompt |
| `status` | Show the account, last sync, folders and custom fields |
| `sync` | Copy your collection and wantlist from Discogs, and log what changed |
| `search [WORDS]` | Search your collection, or your wantlist with `--wants` |
| `show RELEASE_ID` | Show one release with its tracklist and your copies |
| `find [WORDS]` | Search all of Discogs and mark what you own |
| `artist NAME` | List an artist's records and mark what you own. `--missing` leaves those out |
| `label NAME` | The same for a label |
| `versions MASTER_ID` | List every pressing of an album, or use `versions RELEASE_ID --release` |
| `stats` | Count records by decade, genre, style, format, artist, label and year added |
| `check [REPORT]` | List `duplicates`, `versions`, `ungraded`, `unrated`, `uncategorized` or `wanted` records |
| `prices` | Fetch marketplace prices for your records |
| `value` | Rank records by estimated value |
| `deal RELEASE_ID:PRICE[:GRADE] ...` | Compare asking prices with Discogs |
| `history` | Show logged changes, or value over time with `--value` |
| `sql "SELECT ..."` | Run a read-only query |
| `export FILE.csv` | Write the collection to a CSV file |
| `backup` | Save a full backup now. `--list` shows them, and `--folder PATH` chooses where they go |

`search`, `show`, `find`, `artist`, `label`, `versions`, `stats`, `check`, `value`, `deal`, `history`, `sql` and `backup --list` accept `--json`.

## Filters

`search`, `stats`, `prices` and `value` share these filters. Used together, they all have to match.

| Filter | Example |
| :- | :- |
| Words in artist, title, label, catalog number or notes | `search miles davis` |
| `--artist`, `--label`, `--genre`, `--style`, `--format`, `--description` | `--genre jazz --description LP` |
| `--year` | `1977`, `1970-1979`, `1990-` or `-1965` |
| `--rating` | `5`, `4-5`, or `0` for unrated |
| `--added` | `2026-01-01..2026-03-31` or `2026-01-01..` |
| `--folder` | `--folder Jazz` |
| `--field` | `--field "Media Condition=VG+"`, or `--field "Notes="` for empty ones |

Case and accents are ignored, so `bjork` finds Björk.

```
discogs.py search --genre jazz --year 1955-1965 --sort year
discogs.py search --genre jazz --sort random --limit 3
discogs.py stats --genre rock --by label --by decade
```

## Finding gaps

```
discogs.py artist "Bobbi Humphrey" --missing
discogs.py label "Flying Dutchman" --missing --year 1969-1975
discogs.py versions 617727 --release --format Vinyl
```

`artist` and `label` show one row per album. "Own same title" means you have a different entry with the same artist and title, usually another pressing. `artist` leaves out records the artist only appears on or worked on, unless you add `--all-roles`. Both read up to 2,000 entries from Discogs, and say so when there are more. Raise that with `--read`.

## Commands that edit your Discogs account

| Command | What it does |
| :- | :- |
| `add RELEASE_ID [--folder NAME] [--media GRADE] [--sleeve GRADE] [--notes TEXT]` | Add a release |
| `move FOLDER ID ...` | Move copies to a folder |
| `rate 0-5 ID ...` | Rate copies, or clear the rating with 0 |
| `set FIELD VALUE ID ...` | Set a condition, notes or custom field |
| `remove ID ...` | Remove copies |
| `want add RELEASE_ID`, `want remove RELEASE_ID` | Change the wantlist |
| `restore FILE [ID ...]` | Put everything, or only some copies, back to how a backup has it |
| `folder create NAME`, `folder rename OLD NEW`, `folder delete NAME` | Manage folders |

Each one prints a preview and changes nothing until you add `--yes`. With `--yes`, it saves a full backup first.

There are two kinds of id. A **release id** is one pressing on Discogs, and is what `add`, `want` and `show` use. An **instance id** is one physical copy you own, and is what `move`, `rate`, `set` and `remove` use. `search` shows both.

Conditions can be short: `M`, `NM`, `VG+`, `VG`, `G+`, `G`, `F` or `P`.

To edit many records, pipe the ids from a search:

```
discogs.py search --genre jazz --ids | discogs.py move "Jazz" -
```

Run it once to see the preview, then again with `--yes`. Edits stop above 50 records and removals above 10, unless you raise `--max`.

## Photos

Send your assistant photos of records, several at once if you like.

**To add them:** a front cover usually identifies the album, but not which pressing you have. A photo of the barcode, the spine, the back cover or the center label settles that. Say the condition and folder too. You see what was found before anything is added.

**To check a price while shopping:** get the price tag in the picture, or type the price. If you can judge the condition, say so, because it changes the answer. For example: "$25, looks VG+, good price?"

To do this from your phone, use a cloud session or project that is [set up with your token](../skills/discogs-toolkit/references/setup.md). A token saved on your computer isn't available there.

The answer says which figure the verdict rests on. If your assistant can open web pages, it reads the public Discogs page of the release for what copies actually sold for, and compares the price with the median. Otherwise it uses one of these from the API:

| Figure | When it is used | Verdicts |
| :- | :- | :- |
| Discogs' suggested price for that grade | When the seller settings on your Discogs account are filled in | Good up to 75%, fair up to 110%, a bit high up to 140%, then overpriced |
| Lowest current listing, in any condition | Otherwise | Good up to 100%, probably fair if clean up to 150%, unclear up to 250%, then looks high |

The lowest listing is often a worn copy, so filling in the seller settings gives better answers. Each result also links to the release page, which shows past sale prices.
