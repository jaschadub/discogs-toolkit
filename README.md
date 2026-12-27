# Discogs Toolkit

An agent skill to track, search, edit and analyze your [Discogs](https://www.discogs.com) collection and wantlist. You ask in plain words, and your AI assistant does the lookup or prepares the edit.

> Do I own any version of Kind of Blue?
>
> Pick three jazz records I haven't rated yet.
>
> Which records have no condition set?
>
> Move all my 7-inch singles to a folder called Singles.
>
> What changed in my collection since October?
>
> *(photo of a cover)* Add this one, VG+ in a VG sleeve.
>
> *(photo of a price tag)* Is this a good price?
>
> Which of my listings are priced too high?

## What it does

- **Track:** every sync logs records added, removed or edited, and what Discogs says the collection is worth.
- **Search:** filter by artist, label, genre, style, format, year, folder, rating, date added, or any custom field. Searching all of Discogs marks what you already own.
- **Photos:** send pictures of covers, labels or barcodes, and your assistant finds the record on Discogs and adds it once you approve.
- **Check shop prices:** send a picture with the price tag, and your assistant compares it with Discogs and tells you whether you already own the record.
- **Sell:** draft listings from photos with a suggested price and condition notes, and check your inventory for prices that are too high, too low or not moving. Nothing goes on sale until you say so.
- **Edit:** add, move, rate, grade, annotate and remove records, and manage folders and the wantlist. The script only previews an edit until it is told to apply it.
- **Back up and undo:** a full backup is saved before every change, in a folder you choose, and any backup can be restored.
- **Analyze:** counts by decade, genre, label and more, duplicates, ungraded records, price estimates by condition, CSV export, and read-only SQL.

## Install

You need Python 3.9 or later. There are no packages to install.

In Claude Code:

```
/plugin marketplace add jaschadub/discogs-toolkit
/plugin install discogs-toolkit@discogs-toolkit
```

If you installed it under its old name, Discogs Collection, uninstall that first. Your token, database and backups are kept.

On claude.ai, go to Customize > Plugins > Add > Add marketplace and enter `https://github.com/jaschadub/discogs-toolkit`.

For any other assistant that reads `SKILL.md` files and can run Python, copy the `skills/discogs-toolkit` folder into its skills folder.

## Connect your account

1. Go to https://www.discogs.com/settings/developers and choose "Generate new token". The Consumer Key and Consumer Secret of an application do not work here.
2. Ask your assistant to set up Discogs. It gives you a login command to run in your own terminal, where you type the token into a hidden prompt. Don't paste the token into a chat.
3. Ask it to sync your collection.

For cloud sessions, see [setup](skills/discogs-toolkit/references/setup.md).

## Documentation

- [Usage](docs/usage.md): what to ask, and every command
- [Selling](docs/selling.md): drafting listings, pricing and repricing
- [How it works](docs/how-it-works.md): sync, edits, prices, the database and its limits
- [Setup](skills/discogs-toolkit/references/setup.md): tokens, cloud sessions and problems

## Privacy

The script talks only to `api.discogs.com`. For price checks, your assistant may also open the public Discogs page of a release. Your collection is copied into a SQLite database on the machine where the script runs. The token is stored in a file only you can read, and is never sent to another host. Your assistant sees the results of the commands it runs. Photos you send go to the assistant, not to Discogs: only the text read from them is searched for.

## Development

```
python3 -m unittest discover tests
```

The tests run the real command line against a simulated Discogs server, so they need no token and no network.

## License

[MIT](LICENSE). This project is not affiliated with Discogs.
