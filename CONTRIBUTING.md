# Contributing to watchsync

Thanks for helping! Bug reports, testing against your server version, new backends and docs fixes are all welcome.

## Ground rules

- **One file, standard library only.** `watchsync.py` must keep running with a plain `python3 watchsync.py` on macOS, Linux and Windows, Python 3.8+. No third-party packages.
- **Never write without a plan and a backup.** Anything that changes a server goes through the plan → confirm → backup → apply flow.
- **Safe by default.** New behavior that can remove watch state (un-watch, unfavorite) has to be opt-in.
- **No secrets in issues or PRs.** Redact API keys, tokens, URLs and user names from logs and reports.

## Getting started

```bash
git clone https://github.com/eliasthecactus/watchsync.git
cd watchsync
python3 dev/smoke_test.py        # end-to-end test against the mock servers
python3 dev/mock_servers.py      # mock Jellyfin :18096 + Silo :18080 to try things by hand
```

The smoke test must pass before a PR is merged; CI runs it on Linux, macOS and Windows.

## Adding a backend (e.g. Plex)

A backend is a class with these methods (see `JellyfinBackend` and `SiloBackend`):

| Method | Returns |
|---|---|
| `test()` | a short description of the server, or raises `ApiError` |
| `users()` | `[{"id", "name"}]` |
| `catalog(user_id)` | `{item_id: {"id", "type", "title", "year", "keys", "weak", "duration"}}` |
| `state(user_id)` | `{item_id: {"played", "position", "favorite", "last_played", "duration"}}`, only items with some state |
| `apply(user_id, changes, progress)` | a list of error strings |
| `extra_backup(user_id)` | an optional native export, or `None` |

Build matching keys with `movie_keys`, `series_keys` and `episode_keys` so items line up with the other backends. Register the backend in `make_backend`, add it to the wizard, extend `dev/mock_servers.py` with a mock and add checks to `dev/smoke_test.py`.

## Reporting a bug

Please include: the watchsync version (`python3 watchsync.py --version`), your OS and Python version, the server types and versions, the command you ran, and the output with personal details removed. The plan report in `watchsync-data/reports/` helps a lot (redact titles if you prefer).
