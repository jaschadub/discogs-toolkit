# Setup

The user creates a personal access token at https://www.discogs.com/settings/developers ("Generate new token"). It gives full access to their account, so it must not go into the chat, a file in a repository, or a command you run.

## On their own computer

The user runs this in their own terminal and pastes the token at the hidden prompt:

```
python3 /full/path/to/discogs-toolkit/scripts/discogs.py login
```

Without a token, every command that needs one prints this command with its real path filled in. Give the user that command and the link above, not just a mention of "the login command". The token is saved to `~/.config/discogs-toolkit/token`, readable only by them. Setting the `DISCOGS_TOKEN` environment variable also works, and takes priority.

## In a cloud session

1. The environment's network settings must allow `api.discogs.com`.
2. The user stores the token in the environment settings, in one of two ways:
   - **Network secret**: host `api.discogs.com`, header `Authorization`, and `Discogs token=THE_TOKEN` as the whole value. If the form has a Prefix field, leave it empty. Then put `DISCOGS_TOKEN=placeholder` before each command, because the real value is filled in on the way out.
   - **Environment variable**: name `DISCOGS_TOKEN`, value the token alone. It takes effect in a new session.

The token is the one from "Generate new token". The Consumer Key and Consumer Secret of a Discogs application do not work here.

## In a sandbox

Some assistants run commands without network access, or let them write only to the project folder. The scripts need:

- network access to `api.discogs.com`
- to write to `~/.local/share/discogs-toolkit` and `~/.cache/discogs-toolkit`, and to a backup folder kept elsewhere
- to read `~/.config/discogs-toolkit`

The simplest way is for the user to approve the command when their assistant asks to run it outside the sandbox. To allow it for good in Codex, the user can create the first two folders and add this to `~/.codex/config.toml`. If they already have a `default_permissions` or `[features]` entry, merge the two instead of adding a second one:

```toml
default_permissions = "discogs"

[features]
network_proxy = true

[permissions.discogs]
extends = ":workspace"

[permissions.discogs.filesystem]
"~/.local/share/discogs-toolkit" = "write"
"~/.cache/discogs-toolkit" = "write"

[permissions.discogs.network]
enabled = true

[permissions.discogs.network.domains]
"api.discogs.com" = "allow"
```

This applies to everything Codex runs, not only to these scripts.

## Where data is kept

The database is `~/.local/share/discogs-toolkit/collection.db`. Set `DISCOGS_HOME` to keep it in another folder. In a cloud session, point it at storage that outlives the session, or change history and fetched prices are lost. The collection itself is always safe on Discogs.

On a network drive, the script works on a temporary local copy of the database and saves it back at the end, so run one command at a time. If a drive isn't recognized as one and edits stop with a database error, set `DISCOGS_WORKING_COPY=1`.

One database holds one account. Use a second `DISCOGS_HOME` for a second account.

## Problems

- **401, "Invalid consumer token"**: Discogs did not accept the token that was sent. Check that it is a personal token and not a Consumer Key, that a network secret's value is exactly `Discogs token=THE_TOKEN`, with one space and no quotes. Otherwise create a new one.
- **No price suggestions by condition**: Discogs gives them only to accounts with seller settings filled in. `prices` falls back to the lowest current listing.
- **429**: the script waits and retries by itself. Another tool using the same token shares the limit.
