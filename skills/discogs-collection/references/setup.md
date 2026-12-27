# Setup

The user creates a personal access token at https://www.discogs.com/settings/developers ("Generate new token"). It gives full access to their account, so it must not go into the chat, a file in a repository, or a command you run.

## On their own computer

The user runs this in their own terminal and pastes the token at the hidden prompt:

```
python3 /full/path/to/discogs-collection/scripts/discogs.py login
```

Give them the command with the real path to this skill's folder filled in. The token is saved to `~/.config/discogs-collection/token`, readable only by them. Setting the `DISCOGS_TOKEN` environment variable also works, and takes priority.

## In a cloud session

1. The environment's network settings must allow `api.discogs.com`.
2. The user stores the token in the environment settings, in one of two ways:
   - **Network secret**: host `api.discogs.com`, header `Authorization`, and `Discogs token=THE_TOKEN` as the whole value. If the form has a Prefix field, leave it empty. Then put `DISCOGS_TOKEN=placeholder` before each command, because the real value is filled in on the way out.
   - **Environment variable**: name `DISCOGS_TOKEN`, value the token alone. It takes effect in a new session.

The token is the one from "Generate new token". The Consumer Key and Consumer Secret of a Discogs application do not work here.

## Where data is kept

The database is `~/.local/share/discogs-collection/collection.db`. Set `DISCOGS_HOME` to keep it in another folder. In a cloud session, point it at storage that outlives the session, or change history and fetched prices are lost. The collection itself is always safe on Discogs.

On a network drive, the script works on a temporary local copy of the database and saves it back at the end, so run one command at a time. If a drive isn't recognized as one and edits stop with a database error, set `DISCOGS_WORKING_COPY=1`.

One database holds one account. Use a second `DISCOGS_HOME` for a second account.

## Problems

- **401, "Invalid consumer token"**: Discogs did not accept the token that was sent. Check that it is a personal token and not a Consumer Key, that a network secret's value is exactly `Discogs token=THE_TOKEN`, with one space and no quotes. Otherwise create a new one.
- **No price suggestions by condition**: Discogs gives them only to accounts with seller settings filled in. `prices` falls back to the lowest current listing.
- **429**: the script waits and retries by itself. Another tool using the same token shares the limit.
