# How it works

The skill is a set of instructions that tell your assistant when and how to act, and two Python scripts that do the work: `discogs.py` for your collection and `seller.py` for your listings.

## Sync

`sync` reads your whole collection and wantlist, 100 records per request, into a local SQLite database. Searches and statistics use that copy, so they are fast and work offline.

The first sync is the baseline. Each later sync compares Discogs with the local copy and logs what was added, removed or edited. The log starts with your first sync and can't show earlier changes.

Discogs allows 60 requests a minute. The scripts send at most 55 in any minute, counted across every command that uses the same token on your computer, retries included. When that's used up, they say so and wait. They also slow down when Discogs reports that the token is nearly out of requests, for example because another computer is using it, and wait and try again if Discogs says there were too many.

Past sale prices come from public release pages, not the API. Your assistant is told to open those one at a time, only for the records in question, and to stop if Discogs refuses.

## Edits

- Nothing is sent to Discogs without `--yes`.
- A full backup is saved before the first change. If it can't be saved, nothing is changed.
- Just before editing a copy, the script reads it from Discogs again. If it no longer matches the local copy, the edit stops and asks you to sync.
- Each edit is logged with the old and new values. See them with `history`.
- Removing a copy deletes its rating, conditions, notes and date added. Restoring a backup brings back all but the date added.
- If a run stops partway, finished edits are kept. Sync, then repeat the rest.

## Backups

Every command that changes Discogs first reads the whole collection and wantlist from Discogs again, and saves them with folders, ratings, conditions, notes and custom fields. This adds about 10 to 20 seconds. The new file is read back and checked before anything is changed.

Backups are compressed JSON files named by date and time (UTC), and are never deleted automatically. They go to a `backups` folder next to the database. To keep them somewhere else, such as a synced folder or an external drive, run `backup --folder PATH`. If that folder isn't available later, edits stop until it is or you choose another.

`restore` compares a backup with Discogs as it is now, shows the differences, and applies them with `--yes`. It saves a backup of its own first, so a restore can be undone too. Records and wants added after the backup are left alone. A record that was removed is added back as a new copy, so its instance id and date added are new.

Changes to listings back up your listings instead of the collection. Those backups are kept in the same folder and restored with `seller.py restore`.

## Prices

`sync` stores Discogs' own minimum, median and maximum for the whole collection.

`prices` and `value` estimate each record. `prices` makes two requests per release, so 1,000 releases take about 35 minutes. It fetches 100 at a time by default, continues where it stopped, and refetches prices older than 30 days.

`value` uses the Discogs price suggestion for each copy's media condition. Copies without one are assumed VG+. If Discogs gives no suggestion, it uses the lowest current listing. Suggestions by condition need the seller settings on your Discogs account to be filled in. These are estimates and won't match the Discogs totals.

## Files

| What | Where |
| :- | :- |
| Token | `~/.config/discogs-toolkit/token`, or the `DISCOGS_TOKEN` variable |
| Database | `~/.local/share/discogs-toolkit/collection.db` |
| Request times | `~/.cache/discogs-toolkit/`, used to stay within the limit |
| Backups | `~/.local/share/discogs-toolkit/backups/`, or the folder you chose |

If you used this before version 1.5, when it was called Discogs Collection, your existing `discogs-collection` folders stay in use.

Set `DISCOGS_HOME` to keep the database in another folder. Use a different folder for each Discogs account. Deleting the database loses the change log, fetched prices and your choice of backup folder, but nothing on Discogs.

## Querying the database

`sql` runs one read-only query. The most useful tables:

| Table | Contents |
| :- | :- |
| `collection` | One row per copy: `instance_id`, `release_id`, `master_id`, `artist`, `title`, `year`, `label`, `catno`, `format`, `folder`, `rating`, `date_added`, `media`, `sleeve`, `notes` |
| `facets` | `release_id`, `kind`, `value`, where kind is `artist`, `label`, `genre`, `style`, `format` or `description` |
| `wants` | Wantlist: `release_id`, `rating`, `notes`, `date_added` |
| `prices` | `release_id`, `fetched_at`, `currency`, `lowest`, `for_sale`, `suggestions` |
| `snapshots` | Size and value at each sync |
| `listings` | Your items for sale, after `seller.py sync` |
| `changes` | The change log |

```
discogs.py sql "SELECT artist, COUNT(*) AS records FROM collection GROUP BY artist ORDER BY records DESC LIMIT 10"
```

## Limits

- `media`, `sleeve` and `notes` rely on the default Discogs field names. If you renamed those fields, search them with `--field`.
- The collection list from Discogs doesn't include country or tracklists. `show` fetches them for one release at a time.
- These parts of the Discogs API are not covered: user lists, profiles, submissions and contributions, other people's collections, wantlists and inventories, changing the notes or rating of a record already on your wantlist, and signing in with OAuth instead of a personal token.
