<div align="center">

# watchsync

**Move your watch history between Jellyfin / Emby and [Silo](https://github.com/Silo-Server/silo-server).**

Watched state, resume positions and favorites, per user, with a dry run before anything is written and a backup you can roll back to.

[![CI](https://github.com/eliasthecactus/watchsync/actions/workflows/ci.yml/badge.svg)](https://github.com/eliasthecactus/watchsync/actions/workflows/ci.yml)
![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)
![No dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)
![Single file](https://img.shields.io/badge/install-one%20file-blueviolet)
![Platforms](https://img.shields.io/badge/runs%20on-macOS%20%7C%20Linux%20%7C%20Windows-lightgrey)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](LICENSE)

</div>

---

## Why

You're moving from Jellyfin or Emby to Silo (or running both) and don't want everyone in the household to lose track of what they've watched. `watchsync` reads the watch state from one server, matches every movie and episode by its TMDB / IMDb / TVDB ID, shows you what it would change, takes a backup, and writes it to the other server.

## Features

- 📄 **One file, no install.** `watchsync.py` needs Python 3.8+ and nothing else: no pip, no compiler, no Docker.
- 💬 **Interactive.** Asks for servers, URLs, API keys, options and user mapping, tests each connection, and can save it all for later runs.
- 👥 **User mapping.** Every Jellyfin/Emby user maps to a Silo profile (or is skipped). It suggests matches by name, and you can change any of them.
- 🔍 **Plan first.** Shows "3 watched, 2 resume positions, 1 favorite" per user, and every change if you want, before writing anything.
- 💾 **Backups and restore.** The target is backed up automatically before every sync and every restore. One command puts it back exactly as it was.
- 🎯 **Matching by ID, not by path.** Different folder layouts, file names or duplicate versions (1080p + 4K) don't matter.
- 🔁 **Both directions.** Jellyfin/Emby → Silo is the main path. Silo → Jellyfin/Emby works too (experimental).
- 🤖 **Scriptable.** `sync --yes` for cron or Task Scheduler, `--dry-run` to only plan.

## Quick start

```bash
curl -O https://raw.githubusercontent.com/eliasthecactus/watchsync/main/watchsync.py
python3 watchsync.py
```

On Windows, download [`watchsync.py`](watchsync.py) and run `py watchsync.py`.

The menu walks you through it:

```text
watchsync 0.1.0  Jellyfin / Emby ⇄ Silo watch-state sync
    1) sync watch state
    2) back up watch state
    3) restore a backup
    4) manage servers
    5) quit
```

```text
User mapping  jellyfin → silo
    1) alice                        → alice / Alice
    2) Bob                          → alice / Bob
Number to change a mapping, Enter to accept:

alice → alice / Alice
  source items with state: 7, matched: 6, not on target: 1, matched by title: 1
  planned: 3 watched, 2 position, 1 favorite

7 change(s) on silo. What now?
    1) back up the target, then apply
    2) show the changes
    3) quit without writing
```

Once you've saved the setup, later runs are one command:

```bash
python3 watchsync.py sync              # plan, ask, back up, apply
python3 watchsync.py sync --dry-run    # plan only, write nothing
python3 watchsync.py sync --yes        # unattended
python3 watchsync.py sync -i           # ask for servers, mapping and options again
python3 watchsync.py backup silo       # back up every user of a server
python3 watchsync.py restore           # pick a backup from a list
python3 watchsync.py restore watchsync-data/backups/<file>.json --dry-run
```

`-c path/to/config.json` (or the `WATCHSYNC_CONFIG` environment variable) picks another config file.

## Credentials

| Server | What you need |
|---|---|
| **Jellyfin** | An API key: *Dashboard → API Keys*. API keys act as admin, which is needed to list users and write their state. |
| **Emby** | An API key: *Settings → Advanced → API Keys*. |
| **Silo** | Per **account**: an API key (`sa_…`, recommended) or username and password. Every profile on that account becomes a sync user. |

Silo specifics:

- An **account API key** acts as any profile on its own account, without the profile's PIN. Unscoped keys work. For a scoped key, give it `catalog:read`, `watch:read` and `watch:write`.
- A key **only reaches profiles of its own account**. If household members have separate Silo accounts, add each one (the wizard asks "Add another Silo account?").
- With username and password, PIN-protected profiles ask for their PIN. For unattended runs, add `"pins": {"username#profileid": "1234"}` to that Silo server in `watchsync.json`.

> [!IMPORTANT]
> `watchsync.json` stores keys in plain text. The tool makes it readable only by you (`chmod 600`). On Windows, keep it inside your user folder. It's in `.gitignore`.

## How items are matched

Items are matched by provider IDs, never by file path:

| Type | Matched by |
|---|---|
| Movies | TMDB → IMDb → TVDB ID. Optional fallback: normalized title + year, used only when exactly one target movie fits (can be turned off). |
| Episodes | Series ID (TMDB/IMDb/TVDB) + season and episode number, then the episode's own IDs. |
| Series | TMDB/IMDb/TVDB (used for favorites). |

Several source copies of the same movie are combined: watched if any copy is watched, resume point from the most recently played copy. Every plan writes a report (`watchsync-data/reports/*_plan.json`) with each change and every title that couldn't be matched.

## Modes

| Mode | What it does |
|---|---|
| **additive** (default) | Only adds: marks items watched, adds favorites, and sets a resume point when the target has none or the source position is newer. Never un-watches anything. |
| **mirror** | Makes every matched item on the target equal to the source. **This can un-watch items and remove favorites.** Items on the target with no counterpart on the source are never touched. |

## Backups and restore

Before a sync or restore writes anything, the affected target users are backed up to `watchsync-data/backups/`:

- **`<time>_<server>_before-sync.json`**: watchsync's own snapshot (watched, position and favorite per item and user). This is what `restore` uses.
- **`…_silo-profile-export.json`** (Silo only): Silo's native profile export, kept as an extra copy. Silo's import only merges and never deletes, so it can't undo a sync on its own; the watchsync snapshot can.

`restore` compares the server with the backup and sets every difference back, including un-watching items the sync marked. A restore takes a `before-restore` backup first, so a restore can be undone too.

## Limitations

- **Watch dates on Silo:** Silo's API records "now" when an item is marked watched and takes no date. Watched state and positions carry over; original watch dates don't. In the other direction (Silo → Jellyfin/Emby), dates are carried over.
- **Silo history:** un-watching on Silo (mirror mode, restore) keeps the plays in Silo's watch history, but they no longer count as watched. That's how Silo's "mark unwatched" works.
- **Writing to Jellyfin/Emby** works but is **experimental**, and the tool warns when you pick it.
- Jellyfin before 10.9 may have no route for setting a resume position from outside a playback session. If so, those changes are reported as errors; watched state and favorites still sync.
- Silo's API is pre-1.0 and may change. watchsync uses `/api/v2/catalog`, `/progress`, `/favorites`, `/watched/{id}`, `/sync/progress` and `/profile/export`.

> [!NOTE]
> So far watchsync has been tested against the mock servers in [`dev/`](dev/), not across many real server versions. Run `--dry-run` first, and please [open an issue](https://github.com/eliasthecactus/watchsync/issues) if something doesn't match.

## Roadmap

- [x] Jellyfin / Emby → Silo
- [x] Backups and restore
- [x] Silo → Jellyfin / Emby (experimental)
- [ ] **Plex** as source and target (Plex.tv sign-in, managed users)
- [ ] True two-way sync in one run (newest change wins, with a state file to tell removals from new items)
- [ ] Original watch dates into Silo (needs a dated import route on Silo's side)
- [ ] Scheduled mode with a lock file and a short log

## Contributing

Contributions are welcome: bug reports, testing against your server version, new backends (Plex!), or docs. See [CONTRIBUTING.md](CONTRIBUTING.md). The short version: keep it one file and standard library only, and test against `dev/mock_servers.py`.

## Development

`dev/mock_servers.py` starts in-memory mock Jellyfin and Silo servers, so you can try everything without touching a real library:

```bash
python3 dev/mock_servers.py            # Jellyfin on :18096 (key jf_test), Silo on :18080 (key sa_test)
python3 dev/mock_servers.py --legacy   # Jellyfin with only the old /Users/{id}/... routes, like Emby
```

Then add `http://127.0.0.1:18096` and `http://127.0.0.1:18080` in the wizard. `GET /__state` on either port shows what's stored.

`python3 dev/smoke_test.py` runs the whole flow (sync, re-run, restore, mirror, reverse, Emby-style routes, PIN login) against the mocks. CI runs it on Linux, macOS and Windows.

## AI disclosure

watchsync was built with heavy use of AI: most of the code, the Silo API research and this README were produced with an AI coding assistant (Claude by Anthropic), then reviewed, tested and published by a human. Treat it like any young open-source tool: read the dry run before you apply.

## License

[MIT](LICENSE). Not affiliated with Jellyfin, Emby, Silo or Plex.
