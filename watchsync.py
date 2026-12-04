#!/usr/bin/env python3
"""
watchsync: sync watch state (watched, resume position, favorites) between
Jellyfin / Emby and Silo.

One file, Python 3.8+, standard library only. Runs on macOS, Linux and Windows.

    python3 watchsync.py              interactive menu
    python3 watchsync.py sync         run the saved sync (asks before writing)
    python3 watchsync.py sync --yes   run the saved sync without asking
    python3 watchsync.py backup       back up the watch state of a saved server
    python3 watchsync.py restore      restore a backup
    python3 watchsync.py --help       all options
"""

import argparse
import datetime as _dt
import getpass
import hashlib
import json
import os
import platform
import re
import socket
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

VERSION = "0.1.0"
TICKS_PER_SECOND = 10_000_000          # Jellyfin/Emby position unit
MIN_POSITION = 30.0                    # ignore resume points below this (seconds)
POSITION_TOLERANCE = 30.0              # positions closer than this count as equal
DEFAULT_CONFIG = "watchsync.json"
SERVER_TYPES = ("jellyfin", "emby", "silo")


# --------------------------------------------------------------------------- #
# Terminal helpers
# --------------------------------------------------------------------------- #

def _enable_ansi():
    if os.name == "nt":
        os.system("")  # turns on VT processing in Windows 10+ consoles
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError):
                pass
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


_COLOR = _enable_ansi()


def c(text, code):
    return f"\033[{code}m{text}\033[0m" if _COLOR else str(text)


def bold(t): return c(t, "1")
def dim(t): return c(t, "2")
def green(t): return c(t, "32")
def yellow(t): return c(t, "33")
def red(t): return c(t, "31")
def cyan(t): return c(t, "36")


def info(msg=""): print(msg)
def warn(msg): print(yellow("! " + msg))
def err(msg): print(red("x " + msg), file=sys.stderr)
def ok(msg): print(green("✓ ") + msg)


class Abort(Exception):
    """User aborted an interactive prompt."""


def ask(prompt, default=None, secret=False, allow_empty=False):
    suffix = f" [{dim(default)}]" if default not in (None, "") and not secret else ""
    while True:
        try:
            if secret and sys.stdin.isatty():
                val = getpass.getpass(f"{prompt}{suffix}: ")
            else:
                val = input(f"{prompt}{suffix}: ")
        except EOFError:
            raise Abort()
        val = val.strip()
        if not val and default is not None:
            return default
        if val or allow_empty:
            return val
        print(dim("  (a value is needed, Ctrl+C to cancel)"))


def ask_yes(prompt, default=True):
    hint = "Y/n" if default else "y/N"
    while True:
        val = ask(f"{prompt} ({hint})", default="", allow_empty=True).lower()
        if not val:
            return default
        if val in ("y", "yes", "j", "ja"):
            return True
        if val in ("n", "no", "nein"):
            return False


def choose(prompt, options, default=None):
    """options: list of (value, label). Returns the chosen value."""
    for i, (_, label) in enumerate(options, 1):
        print(f"  {cyan(str(i)):>3}) {label}")
    default_idx = None
    if default is not None:
        for i, (v, _) in enumerate(options, 1):
            if v == default:
                default_idx = str(i)
    while True:
        val = ask(prompt, default=default_idx)
        if val.isdigit() and 1 <= int(val) <= len(options):
            return options[int(val) - 1][0]
        print(dim(f"  enter a number from 1 to {len(options)}"))


class Progress:
    """Single-line progress counter (only drawn on a terminal)."""

    def __init__(self, label, total=None):
        self.label, self.total, self.n = label, total, 0
        self.tty = sys.stdout.isatty()
        self._last = 0.0

    def step(self, n=1):
        self.n += n
        now = time.time()
        if self.tty and (now - self._last > 0.1 or (self.total and self.n >= self.total)):
            self._last = now
            tot = f"/{self.total}" if self.total else ""
            sys.stdout.write(f"\r  {self.label}: {self.n}{tot}   ")
            sys.stdout.flush()

    def done(self, suffix=""):
        if self.tty:
            sys.stdout.write("\r" + " " * 70 + "\r")
        tot = f"/{self.total}" if self.total else ""
        print(f"  {self.label}: {self.n}{tot} {suffix}".rstrip())


# --------------------------------------------------------------------------- #
# Small utilities
# --------------------------------------------------------------------------- #

def now_iso():
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def stamp():
    return _dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")


def parse_time(value):
    """ISO-8601 string to epoch seconds (None when missing or unreadable)."""
    if not value or not isinstance(value, str):
        return None
    v = value.strip().replace("Z", "+00:00")
    # Jellyfin sends 7 fractional digits; Python wants at most 6
    v = re.sub(r"\.(\d{6})\d+", r".\1", v)
    try:
        d = _dt.datetime.fromisoformat(v)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=_dt.timezone.utc)
    t = d.timestamp()
    return t if t > 86400 else None   # 0001-01-01 means "never" on Jellyfin


def q(value):
    return urllib.parse.quote(str(value), safe="")


def norm_title(title):
    t = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode()
    t = re.sub(r"^(the|a|an|der|die|das|le|la|les)\s+", "", t.lower())
    return re.sub(r"[^a-z0-9]+", "", t)


def fmt_pos(seconds):
    s = int(seconds or 0)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def empty_state():
    return {"played": False, "position": 0.0, "favorite": False,
            "last_played": None, "duration": 0.0}


def has_state(s):
    return bool(s and (s.get("played") or s.get("favorite") or (s.get("position") or 0) >= MIN_POSITION))


def device_id():
    return "watchsync-" + hashlib.sha1(socket.gethostname().encode()).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# Matching keys
# --------------------------------------------------------------------------- #
#
# Every catalog item gets a list of keys, strongest first. An item on the
# source matches the target item that shares its first key found on the
# target. Episodes are matched by series id + season/episode number first,
# then by their own ids. Title + year is a weak fallback for movies only.

def _ids(tmdb=None, imdb=None, tvdb=None):
    out = []
    if tmdb not in (None, "", 0, "0"):
        out.append(("tmdb", str(tmdb).strip()))
    if imdb:
        out.append(("imdb", str(imdb).strip().lower()))
    if tvdb not in (None, "", 0, "0"):
        out.append(("tvdb", str(tvdb).strip()))
    return out


def movie_keys(ids, title, year):
    keys = [f"movie:{k}:{v}" for k, v in ids]
    weak = [f"movie:title:{norm_title(title)}:{year}"] if title and year else []
    return keys, weak


def series_keys(ids):
    return [f"series:{k}:{v}" for k, v in ids]


def episode_keys(series_key_list, season, episode, own_ids):
    keys = []
    if season is not None and episode is not None:
        keys += [f"ep:{sk}:s{int(season)}e{int(episode)}" for sk in series_key_list]
    keys += [f"episode:{k}:{v}" for k, v in own_ids]
    return keys


def provider_ids(pids):
    """Jellyfin/Emby ProviderIds dict to (tmdb, imdb, tvdb)."""
    low = {str(k).lower(): v for k, v in (pids or {}).items() if v}
    return _ids(low.get("tmdb"), low.get("imdb"), low.get("tvdb"))


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

class ApiError(Exception):
    def __init__(self, status, message, body=""):
        super().__init__(message)
        self.status, self.body = status, body

    def __str__(self):
        extra = f" {self.body.strip()[:300]}" if self.body else ""
        return f"{self.args[0]}{extra}"


class Http:
    def __init__(self, base_url, headers=None, insecure=False, timeout=60):
        self.base = base_url.rstrip("/")
        self.headers = {"Accept": "application/json",
                        "User-Agent": f"watchsync/{VERSION}"}
        self.headers.update(headers or {})
        self.timeout = timeout
        self.ctx = ssl._create_unverified_context() if insecure else None

    def request(self, method, path, params=None, body=None, headers=None, retries=4):
        url = self.base + path
        if params:
            pairs = [(k, v) for k, v in params.items() if v is not None]
            if pairs:
                url += ("&" if "?" in url else "?") + urllib.parse.urlencode(pairs, doseq=True)
        data = None
        hdrs = dict(self.headers)
        hdrs.update(headers or {})
        if body is not None:
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        idempotent = method in ("GET", "PUT", "DELETE", "HEAD")
        for attempt in range(retries + 1):
            req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as r:
                    payload = r.read()
                if not payload:
                    return None
                try:
                    return json.loads(payload)
                except ValueError:
                    return payload.decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                text = e.read().decode("utf-8", "replace")
                # 429 is refused before any work, so it is always safe to repeat
                retry = e.code == 429 or (idempotent and e.code in (502, 503, 504))
                if retry and attempt < retries:
                    wait = e.headers.get("Retry-After")
                    wait = float(wait) if wait and wait.isdigit() else 2 ** attempt
                    time.sleep(min(wait, 60))
                    continue
                raise ApiError(e.code, f"{method} {path} -> HTTP {e.code}", text)
            except (urllib.error.URLError, socket.timeout, ConnectionError, TimeoutError) as e:
                if idempotent and attempt < retries:
                    time.sleep(2 ** attempt)
                    continue
                reason = getattr(e, "reason", e)
                raise ApiError(0, f"{method} {self.base}{path}: {reason}")
        raise ApiError(0, f"{method} {path}: gave up")


# --------------------------------------------------------------------------- #
# Backends
# --------------------------------------------------------------------------- #
#
# A backend exposes:
#   test()                     -> short description of the server
#   users()                    -> [{"id", "name"}]
#   catalog(user_id)           -> {item_id: {"id","type","title","year","keys","weak","duration"}}
#   state(user_id)             -> {item_id: state}  (only items that have some state)
#   apply(user_id, changes, progress)  -> list of error strings
#   extra_backup(user_id)      -> optional native export (dict) or None
#
# state = {"played", "position" (s), "favorite", "last_played" (iso), "duration" (s)}
# change = {"id", "title", "set": {"played"?, "position"?, "favorite"?, "last_played"?, "duration"?}}

class Backend:
    type = ""
    can_write = True

    def __init__(self, name, cfg):
        self.name, self.cfg = name, cfg
        self.url = cfg["url"].rstrip("/")

    @property
    def label(self):
        return f"{self.name} ({self.type}, {self.url})"

    def extra_backup(self, user_id):
        return None


class JellyfinBackend(Backend):
    """Jellyfin 10.8+ and Emby 4.x, authenticated with an admin API key."""

    def __init__(self, name, cfg):
        super().__init__(name, cfg)
        self.type = cfg["type"]
        key = cfg["api_key"]
        auth = (f'MediaBrowser Client="watchsync", Device="{platform.node() or "watchsync"}", '
                f'DeviceId="{device_id()}", Version="{VERSION}", Token="{key}"')
        self.http = Http(self.url, {"X-Emby-Token": key, "Authorization": auth,
                                    "X-Emby-Authorization": auth},
                         insecure=cfg.get("insecure", False))
        self._loaded = {}
        self._route = {}

    # Jellyfin 10.9+ moved user routes to /UserItems etc.; older Jellyfin and
    # Emby use /Users/{id}/...  Try the variants in order and remember the one
    # that answered.
    def _call(self, name, variants):
        if name in self._route:
            return variants[self._route[name]][1]()
        last = None
        for i, (is_known, fn) in enumerate(variants):
            if not is_known:
                continue
            try:
                res = fn()
                self._route[name] = i
                return res
            except ApiError as e:
                if e.status in (404, 405):
                    last = e
                    continue
                raise
        raise last or ApiError(0, f"{name}: no route")

    @property
    def _jf(self):
        return self.type == "jellyfin"

    def test(self):
        si = self.http.request("GET", "/System/Info")
        product = si.get("ProductName") or self.type.title()
        return f"{product} {si.get('Version', '?')} '{si.get('ServerName', '')}'"

    def users(self):
        res = self.http.request("GET", "/Users")
        return [{"id": u["Id"], "name": u.get("Name", u["Id"])} for u in res]

    def _load(self, user_id):
        if user_id in self._loaded:
            return self._loaded[user_id]
        params = {"Recursive": "true", "IncludeItemTypes": "Movie,Series,Episode",
                  "Fields": "ProviderIds,ProductionYear", "EnableUserData": "true",
                  "EnableImages": "false", "Limit": 500}
        raw, start = [], 0
        prog = Progress(f"{self.name}: reading library")
        while True:
            p = dict(params, StartIndex=start)
            res = self._call("items", [
                (self._jf, lambda: self.http.request("GET", "/Items", dict(p, userId=user_id))),
                (True, lambda: self.http.request("GET", f"/Users/{q(user_id)}/Items", p)),
            ])
            items = res.get("Items") or []
            raw += items
            prog.step(len(items))
            start += len(items)
            if not items or start >= (res.get("TotalRecordCount") or 0):
                break
        prog.done("items")

        series = {}
        for it in raw:
            if it.get("Type") == "Series":
                series[it["Id"]] = series_keys(provider_ids(it.get("ProviderIds")))
        catalog, state = {}, {}
        for it in raw:
            t = it.get("Type")
            ids = provider_ids(it.get("ProviderIds"))
            title, year = it.get("Name", ""), it.get("ProductionYear")
            weak = []
            if t == "Movie":
                keys, weak = movie_keys(ids, title, year)
                typ = "movie"
            elif t == "Series":
                keys, typ = series_keys(ids), "series"
            else:
                keys = episode_keys(series.get(it.get("SeriesId"), []),
                                    it.get("ParentIndexNumber"), it.get("IndexNumber"), ids)
                typ = "episode"
                if it.get("SeriesName"):
                    title = (f"{it['SeriesName']} S{it.get('ParentIndexNumber', 0):02d}"
                             f"E{it.get('IndexNumber', 0):02d}")
            duration = (it.get("RunTimeTicks") or 0) / TICKS_PER_SECOND
            catalog[it["Id"]] = {"id": it["Id"], "type": typ, "title": title, "year": year,
                                 "keys": keys, "weak": weak, "duration": duration}
            ud = it.get("UserData") or {}
            s = {"played": bool(ud.get("Played")) if typ != "series" else False,
                 "position": (ud.get("PlaybackPositionTicks") or 0) / TICKS_PER_SECOND,
                 "favorite": bool(ud.get("IsFavorite")),
                 "last_played": ud.get("LastPlayedDate") if parse_time(ud.get("LastPlayedDate")) else None,
                 "duration": duration}
            if has_state(s):
                state[it["Id"]] = s
        self._loaded[user_id] = (catalog, state)
        return catalog, state

    def catalog(self, user_id):
        return self._load(user_id)[0]

    def state(self, user_id):
        return self._load(user_id)[1]

    def forget(self, user_id):
        self._loaded.pop(user_id, None)

    def _played(self, user_id, item_id, played, when=None):
        method = "POST" if played else "DELETE"
        t = parse_time(when) if played else None
        iso = compact = None
        if t:
            d = _dt.datetime.fromtimestamp(t, _dt.timezone.utc)
            iso, compact = d.strftime("%Y-%m-%dT%H:%M:%SZ"), d.strftime("%Y%m%d%H%M%S")
        self._call("played", [
            (self._jf, lambda: self.http.request(method, f"/UserPlayedItems/{q(item_id)}",
                                                 {"userId": user_id, "datePlayed": iso})),
            (True, lambda: self.http.request(method, f"/Users/{q(user_id)}/PlayedItems/{q(item_id)}",
                                             {"DatePlayed": compact})),
        ])

    def _favorite(self, user_id, item_id, fav):
        method = "POST" if fav else "DELETE"
        self._call("favorite", [
            (self._jf, lambda: self.http.request(method, f"/UserFavoriteItems/{q(item_id)}",
                                                 {"userId": user_id})),
            (True, lambda: self.http.request(method, f"/Users/{q(user_id)}/FavoriteItems/{q(item_id)}")),
        ])

    def _position(self, user_id, item_id, seconds, current):
        body = {"PlaybackPositionTicks": int(seconds * TICKS_PER_SECOND),
                "Played": bool(current.get("played")),
                "IsFavorite": bool(current.get("favorite"))}
        self._call("userdata", [
            (self._jf, lambda: self.http.request("POST", f"/UserItems/{q(item_id)}/UserData",
                                                 {"userId": user_id}, body)),
            (True, lambda: self.http.request("POST", f"/Users/{q(user_id)}/Items/{q(item_id)}/UserData",
                                             body=body)),
        ])

    def apply(self, user_id, changes, progress=None):
        errors = []
        state = self.state(user_id)
        for ch in changes:
            cur = dict(state.get(ch["id"]) or empty_state())
            st = ch["set"]
            try:
                if "played" in st:
                    self._played(user_id, ch["id"], st["played"], st.get("last_played"))
                    cur["played"], cur["position"] = st["played"], 0.0
                if "favorite" in st:
                    self._favorite(user_id, ch["id"], st["favorite"])
                    cur["favorite"] = st["favorite"]
                if "position" in st:
                    self._position(user_id, ch["id"], st["position"], cur)
            except ApiError as e:
                errors.append(f"{ch.get('title') or ch['id']}: {e}")
            if progress:
                progress.step()
        self.forget(user_id)
        return errors


class SiloBackend(Backend):
    """Silo native API v2. One or more accounts; every profile is a user."""

    type = "silo"

    def __init__(self, name, cfg, pin_prompt=None):
        super().__init__(name, cfg)
        self.pin_prompt = pin_prompt
        self.accounts = []         # [{"cfg", "http", "username", "is_key"}]
        self._users = None         # user_id -> (account, profile)
        self._profile_tokens = {}
        self._catalog = {}
        self._state = {}

    # -- sessions --------------------------------------------------------- #
    def _connect(self):
        if self.accounts:
            return
        for acc in self.cfg.get("accounts", []):
            http = Http(self.url, {"X-Silo-Device-Id": device_id(),
                                   "X-Silo-Device-Name": "watchsync"},
                        insecure=self.cfg.get("insecure", False))
            a = {"cfg": acc, "http": http, "is_key": acc.get("auth") == "apikey"}
            self._login(a)
            me = self._req(a, "GET", "/api/v2/account/me")
            a["username"] = me.get("username") or str(me.get("id"))
            a["role"] = me.get("role")
            self.accounts.append(a)

    def _login(self, a):
        acc = a["cfg"]
        if a["is_key"]:
            token = acc["api_key"]
        else:
            res = a["http"].request("POST", "/api/v2/auth/login",
                                    body={"username": acc["username"], "password": acc["password"]})
            token = res["access_token"]
        a["http"].headers["Authorization"] = f"Bearer {token}"

    def _req(self, a, method, path, params=None, body=None, profile=None):
        headers = {}
        if profile is not None:
            headers["X-Profile-Id"] = str(profile["id"])
            tok = self._profile_tokens.get((a["username"] if "username" in a else id(a), str(profile["id"])))
            if tok:
                headers["X-Profile-Token"] = tok
        try:
            return a["http"].request(method, path, params, body, headers)
        except ApiError as e:
            if e.status == 401 and not a["is_key"]:
                self._login(a)            # access token expired: sign in again once
                return a["http"].request(method, path, params, body, headers)
            raise

    def _pages(self, a, path, params, profile, label=None):
        params = dict(params or {})
        prog = Progress(label) if label else None
        cursor = None
        while True:
            res = self._req(a, "GET", path, dict(params, cursor=cursor), profile=profile)
            items = (res or {}).get("items") or []
            if prog:
                prog.step(len(items))
            yield from items
            page = (res or {}).get("page") or {}
            cursor = page.get("next_cursor")
            if not cursor or not page.get("has_more", True) or not items:
                break
        if prog:
            prog.done("items")

    def test(self):
        self._connect()
        names = ", ".join(f"{a['username']}{' (admin)' if a.get('role') == 'admin' else ''}"
                          for a in self.accounts)
        return f"Silo, signed in as {names}"

    def users(self):
        self._connect()
        if self._users is None:
            self._users = {}
            for a in self.accounts:
                res = self._req(a, "GET", "/api/v2/profiles")
                for p in res.get("items") or []:
                    uid = f"{a['username']}#{p['id']}"
                    self._users[uid] = (a, p)
        return [{"id": uid, "name": f"{a['username']} / {p.get('name') or p['id']}"
                 + (" (PIN)" if p.get("has_pin") and not a["is_key"] else "")}
                for uid, (a, p) in self._users.items()]

    def _user(self, user_id):
        self.users()
        if user_id not in self._users:
            raise ApiError(0, f"Silo profile {user_id} not found (removed, or its account is not configured)")
        a, p = self._users[user_id]
        key = (a["username"], str(p["id"]))
        # An API key skips the PIN gate; a password sign-in needs the PIN
        if p.get("has_pin") and not a["is_key"] and key not in self._profile_tokens:
            pin = (self.cfg.get("pins") or {}).get(user_id)
            if not pin and self.pin_prompt:
                pin = self.pin_prompt(f"PIN for Silo profile {a['username']} / {p.get('name')}")
            if not pin:
                raise ApiError(403, f"profile {user_id} has a PIN; none given")
            res = self._req(a, "POST", f"/api/v2/profiles/{q(p['id'])}/verify-pin", body={"pin": pin})
            if not res or not res.get("profile_token"):
                raise ApiError(403, f"PIN for {user_id} was not accepted")
            self._profile_tokens[key] = res["profile_token"]
        return a, p

    # -- reading ---------------------------------------------------------- #
    def catalog(self, user_id):
        if user_id in self._catalog:
            return self._catalog[user_id]
        a, p = self._user(user_id)
        raw = {}
        for typ in ("movie", "series", "episode"):
            try:
                for it in self._pages(a, "/api/v2/catalog", {"type": typ, "limit": 200}, p,
                                      f"{self.name}: reading {typ} items"):
                    raw[it["content_id"]] = dict(it, type=it.get("type") or typ)
            except ApiError as e:
                if typ != "episode" or e.status not in (400, 404, 422):
                    raise
        # Older servers may not list episodes directly: walk the series instead
        if not any(v["type"] == "episode" for v in raw.values()):
            series_ids = [k for k, v in raw.items() if v["type"] == "series"]
            prog = Progress(f"{self.name}: reading episodes per series", len(series_ids))
            for sid in series_ids:
                for ep in self._pages(a, f"/api/v2/catalog/items/{q(sid)}/episodes", {}, p):
                    raw[ep["content_id"]] = dict(ep, type="episode", series_id=sid,
                                                 series_title=raw[sid].get("title"))
                prog.step()
            prog.done("series")

        series = {k: series_keys(_ids(v.get("tmdb_id"), v.get("imdb_id"), v.get("tvdb_id")))
                  for k, v in raw.items() if v["type"] == "series"}
        cat = {}
        for cid, v in raw.items():
            ids = _ids(v.get("tmdb_id"), v.get("imdb_id"), v.get("tvdb_id"))
            title, year, weak = v.get("title") or cid, v.get("year"), []
            if v["type"] == "movie":
                keys, weak = movie_keys(ids, title, year)
            elif v["type"] == "series":
                keys = series[cid]
            elif v["type"] == "episode":
                keys = episode_keys(series.get(v.get("series_id"), []),
                                    v.get("season_number"), v.get("episode_number"), ids)
                st = v.get("series_title")
                if st:
                    title = f"{st} S{v.get('season_number') or 0:02d}E{v.get('episode_number') or 0:02d}"
            else:
                continue
            duration = v.get("duration_seconds") or (v.get("runtime") or 0) * 60
            cat[cid] = {"id": cid, "type": v["type"], "title": title, "year": year,
                        "keys": keys, "weak": weak, "duration": float(duration or 0)}
        self._catalog[user_id] = cat
        return cat

    def state(self, user_id):
        if user_id in self._state:
            return self._state[user_id]
        a, p = self._user(user_id)
        state = {}
        for e in self._pages(a, "/api/v2/progress", {"limit": 200}, p, f"{self.name}: reading progress"):
            state[e["media_item_id"]] = {
                "played": bool(e.get("completed")),
                "position": float(e.get("position_seconds") or 0),
                "favorite": False,
                "last_played": e.get("updated_at"),
                "duration": float(e.get("duration_seconds") or 0)}
        for f in self._pages(a, "/api/v2/favorites", {"limit": 200}, p, f"{self.name}: reading favorites"):
            state.setdefault(f["content_id"], empty_state())["favorite"] = True
        state = {k: v for k, v in state.items() if has_state(v)}
        self._state[user_id] = state
        return state

    def extra_backup(self, user_id):
        a, p = self._user(user_id)
        return self._req(a, "GET", "/api/v2/profile/export", profile=p)

    # -- writing ---------------------------------------------------------- #
    def apply(self, user_id, changes, progress=None):
        a, p = self._user(user_id)
        errors = []
        cat = self._catalog.get(user_id, {})

        def run(ch, method, path, body=None, ok404=False):
            try:
                self._req(a, method, path, body=body, profile=p)
                return True
            except ApiError as e:
                if ok404 and e.status == 404:
                    return True
                errors.append(f"{ch.get('title') or ch['id']}: {e}")
                return False

        positions = []
        for ch in changes:
            st, cid = ch["set"], ch["id"]
            path_id = q(cid)
            if "played" in st:
                # Silo records "now" as the watch date; the API takes no date here
                run(ch, "POST" if st["played"] else "DELETE", f"/api/v2/watched/{path_id}")
            if "favorite" in st:
                run(ch, "PUT" if st["favorite"] else "DELETE", f"/api/v2/favorites/{path_id}", ok404=not st["favorite"])
            if "position" in st:
                if st["position"] > 0:
                    dur = st.get("duration") or (cat.get(cid) or {}).get("duration") or 0
                    positions.append((ch, {"media_item_id": cid,
                                           "position_ms": int(st["position"] * 1000),
                                           "duration_ms": int(dur * 1000),
                                           "force_overwrite": True,
                                           "client_ref": f"ws{len(positions)}"}))
                elif not st.get("played"):
                    run(ch, "DELETE", f"/api/v2/progress/{path_id}/position", ok404=True)
            if progress and not ("position" in st and st["position"] > 0):
                progress.step()

        for i in range(0, len(positions), 100):
            chunk = positions[i:i + 100]
            try:
                res = self._req(a, "POST", "/api/v2/sync/progress",
                                body={"items": [b for _, b in chunk]}, profile=p)
                for r in (res or {}).get("items") or []:
                    if r.get("status") == "failure":
                        ch = chunk[r.get("index", 0)][0]
                        f = r.get("failure") or {}
                        errors.append(f"{ch.get('title') or ch['id']}: {f.get('status', '')} {f.get('detail') or f.get('title') or 'failed'}")
            except ApiError as e:
                errors += [f"{ch.get('title') or ch['id']}: {e}" for ch, _ in chunk]
            if progress:
                progress.step(len(chunk))
        self._state.pop(user_id, None)
        return errors


def make_backend(name, cfg, pin_prompt=None):
    t = cfg.get("type")
    if t in ("jellyfin", "emby"):
        return JellyfinBackend(name, cfg)
    if t == "silo":
        return SiloBackend(name, cfg, pin_prompt)
    if t == "plex":
        raise SystemExit("Plex is on the roadmap but not supported yet.")
    raise SystemExit(f"Unknown server type '{t}' for '{name}'.")


# --------------------------------------------------------------------------- #
# Matching and planning
# --------------------------------------------------------------------------- #

class Matcher:
    def __init__(self, target_catalog, use_titles=True):
        self.index, self.weak = {}, {}
        for item in target_catalog.values():
            for k in item["keys"]:
                self.index.setdefault(k, []).append(item["id"])
            for k in item.get("weak") or []:
                self.weak.setdefault(k, []).append(item["id"])
        self.use_titles = use_titles

    def match(self, item):
        for k in item["keys"]:
            if k in self.index:
                return self.index[k], "id"
        if self.use_titles:
            for k in item.get("weak") or []:
                hits = self.weak.get(k) or []
                if len(hits) == 1:        # never guess between two candidates
                    return hits, "title"
        return [], None


def combine(states):
    """Several source items that map to one target (duplicates) -> one state."""
    out = empty_state()
    newest = None
    for s in states:
        out["played"] = out["played"] or s["played"]
        out["favorite"] = out["favorite"] or s["favorite"]
        out["duration"] = max(out["duration"], s.get("duration") or 0)
        t = parse_time(s.get("last_played")) or 0
        if newest is None or t > newest:
            newest = t
            out["last_played"] = s.get("last_played")
            out["position"] = s.get("position") or 0
    return out


def plan_sync(src_cat, src_state, dst_cat, dst_state, opts):
    """Returns (changes, report)."""
    mirror = opts.get("mode") == "mirror"
    matcher = Matcher(dst_cat, opts.get("title_fallback", True))
    per_target, unmatched, by_title = {}, [], 0
    # additive: only items with state matter; mirror: every matched item counts
    source_ids = src_cat.keys() if mirror else src_state.keys()
    for sid in source_ids:
        item = src_cat.get(sid)
        if not item:
            continue
        s = src_state.get(sid) or empty_state()
        hits, how = matcher.match(item)
        if not hits:
            if has_state(s):
                unmatched.append(item["title"] + (f" ({item['year']})" if item.get("year") and item["type"] == "movie" else ""))
            continue
        by_title += how == "title" and has_state(s)
        for tid in hits:
            per_target.setdefault(tid, []).append(s)

    changes = []
    for tid, states in per_target.items():
        s = combine(states)
        d = dst_state.get(tid) or empty_state()
        t_item = dst_cat.get(tid) or {}
        is_series = t_item.get("type") == "series"
        st = {}
        if opts.get("played", True) and not is_series:
            if s["played"] and not d["played"]:
                st["played"] = True
                if s.get("last_played"):
                    st["last_played"] = s["last_played"]
            elif mirror and not s["played"] and d["played"]:
                st["played"] = False
        if opts.get("progress", True) and not is_series and not s["played"]:
            target_played = st.get("played", d["played"])
            if s["position"] >= MIN_POSITION and not target_played:
                if abs(s["position"] - d["position"]) > POSITION_TOLERANCE:
                    newer = (parse_time(s.get("last_played")) or 0) >= (parse_time(d.get("last_played")) or 0)
                    if mirror or d["position"] < MIN_POSITION or newer:
                        st["position"] = s["position"]
                        st["duration"] = s.get("duration") or t_item.get("duration") or 0
            elif mirror and s["position"] < MIN_POSITION and d["position"] >= MIN_POSITION and not target_played:
                st["position"] = 0.0
        if opts.get("favorites", True):
            if s["favorite"] and not d["favorite"]:
                st["favorite"] = True
            elif mirror and not s["favorite"] and d["favorite"]:
                st["favorite"] = False
        if st:
            changes.append({"id": tid, "title": t_item.get("title", tid), "set": st})

    report = {"source_with_state": sum(1 for v in src_state.values() if has_state(v)),
              "matched_targets": len(per_target), "unmatched": sorted(set(unmatched)),
              "matched_by_title": by_title}
    return changes, report


def plan_restore(backup_state, current_state, catalog):
    """Changes that turn current_state back into backup_state."""
    changes = []
    for iid in set(backup_state) | set(current_state):
        b = backup_state.get(iid) or empty_state()
        cur = current_state.get(iid) or empty_state()
        st = {}
        if b["played"] != cur["played"]:
            st["played"] = b["played"]
            if b["played"] and b.get("last_played"):
                st["last_played"] = b["last_played"]
        cur_pos = 0.0 if "played" in st else cur["position"]
        b_pos = b["position"] if b["position"] >= MIN_POSITION else 0.0
        if abs(b_pos - cur_pos) > POSITION_TOLERANCE or (b_pos == 0 and cur_pos >= MIN_POSITION):
            st["position"] = b_pos
            st["duration"] = b.get("duration") or (catalog.get(iid) or {}).get("duration") or 0
        if b["favorite"] != cur["favorite"]:
            st["favorite"] = b["favorite"]
        if st:
            title = (catalog.get(iid) or {}).get("title") or b.get("title") or cur.get("title") or iid
            changes.append({"id": iid, "title": title, "set": st})
    return changes


def summarize(changes):
    n = {"watched": 0, "unwatched": 0, "position": 0, "position cleared": 0,
         "favorite": 0, "unfavorite": 0}
    for ch in changes:
        st = ch["set"]
        if "played" in st:
            n["watched" if st["played"] else "unwatched"] += 1
        if "position" in st:
            n["position" if st["position"] > 0 else "position cleared"] += 1
        if "favorite" in st:
            n["favorite" if st["favorite"] else "unfavorite"] += 1
    return ", ".join(f"{v} {k}" for k, v in n.items() if v) or "nothing to change"


def describe(ch):
    parts = []
    st = ch["set"]
    if "played" in st:
        parts.append(green("watched") if st["played"] else yellow("unwatched"))
    if "position" in st:
        parts.append(f"resume {fmt_pos(st['position'])}" if st["position"] > 0 else "clear resume")
    if "favorite" in st:
        parts.append("♥ favorite" if st["favorite"] else "remove favorite")
    return f"{ch['title']}: {', '.join(parts)}"


# --------------------------------------------------------------------------- #
# Config and data folders
# --------------------------------------------------------------------------- #

class Config:
    def __init__(self, path):
        self.path = os.path.abspath(path)
        self.data = {"servers": {}, "sync": {}}
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f)
            self.data.setdefault("servers", {})
            self.data.setdefault("sync", {})

    @property
    def servers(self):
        return self.data["servers"]

    @property
    def sync(self):
        return self.data["sync"]

    @property
    def data_dir(self):
        d = self.data.get("data_dir") or os.path.join(os.path.dirname(self.path), "watchsync-data")
        return d if os.path.isabs(d) else os.path.join(os.path.dirname(self.path), d)

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2)
        os.replace(tmp, self.path)
        if os.name != "nt":
            os.chmod(self.path, 0o600)   # holds API keys


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)
    if os.name != "nt":
        os.chmod(path, 0o600)
    return path


def safe(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:60]


# --------------------------------------------------------------------------- #
# Backup / restore
# --------------------------------------------------------------------------- #

def take_backup(cfg, backend, user_ids, reason="manual", names=None):
    """Snapshot watch state of the given users. Returns the backup file path."""
    names = names or {}
    folder = os.path.join(cfg.data_dir, "backups")
    base = f"{stamp()}_{safe(backend.name)}_{reason}"
    doc = {"tool": "watchsync", "version": VERSION, "created": now_iso(), "reason": reason,
           "server": {"name": backend.name, "type": backend.type, "url": backend.url},
           "users": {}}
    for uid in user_ids:
        info(f"  backing up {names.get(uid, uid)}")
        cat = backend.catalog(uid)
        state = backend.state(uid)
        entry = {"name": names.get(uid, uid),
                 "state": {k: dict(v, title=(cat.get(k) or {}).get("title", k)) for k, v in state.items()}}
        try:
            extra = backend.extra_backup(uid)
        except ApiError as e:
            warn(f"native export for {names.get(uid, uid)} failed ({e}); the watchsync backup is still complete")
            extra = None
        if extra:
            fn = f"{base}_{safe(uid)}_silo-profile-export.json"
            write_json(os.path.join(folder, fn), extra)
            entry["native_export"] = fn
        doc["users"][uid] = entry
    path = write_json(os.path.join(folder, base + ".json"), doc)
    total = sum(len(u["state"]) for u in doc["users"].values())
    ok(f"backup written: {path} ({len(user_ids)} user(s), {total} items with state)")
    return path


def list_backups(cfg):
    folder = os.path.join(cfg.data_dir, "backups")
    if not os.path.isdir(folder):
        return []
    out = []
    for fn in sorted(os.listdir(folder), reverse=True):
        if fn.endswith(".json") and "_silo-profile-export" not in fn:
            try:
                with open(os.path.join(folder, fn), encoding="utf-8") as f:
                    doc = json.load(f)
                if doc.get("tool") == "watchsync":
                    out.append((os.path.join(folder, fn), doc))
            except (OSError, ValueError):
                continue
    return out


# --------------------------------------------------------------------------- #
# Interactive setup
# --------------------------------------------------------------------------- #

def prompt_pin(label):
    return ask(label, secret=True, allow_empty=True) or None


def wizard_server(cfg, wanted_role=""):
    info(bold(f"\nAdd a server{(' (' + wanted_role + ')') if wanted_role else ''}"))
    typ = choose("Server type", [("jellyfin", "Jellyfin"), ("emby", "Emby"), ("silo", "Silo"),
                                 ("plex", dim("Plex (roadmap, not supported yet)"))])
    if typ == "plex":
        warn("Plex is not supported yet; it is on the roadmap.")
        return None
    while True:
        url = ask("URL (e.g. http://192.168.1.10:8096)")
        if not re.match(r"^https?://", url):
            url = "http://" + url
        s = {"type": typ, "url": url.rstrip("/")}
        if url.startswith("https://") and not ask_yes("Verify the TLS certificate?", True):
            s["insecure"] = True
        if typ in ("jellyfin", "emby"):
            where = "Dashboard > API Keys" if typ == "jellyfin" else "Settings > Advanced > API Keys"
            info(dim(f"  Create an API key in {where}. It needs admin rights to list users."))
            s["api_key"] = ask("API key", secret=True)
        else:
            s["accounts"] = []
            info(dim("  Every Silo account you add contributes its profiles as sync users.\n"
                     "  An API key (sa_...) acts as any profile on its account without a PIN;\n"
                     "  create one under your account's API keys. Username/password also works."))
            while True:
                how = choose("Sign in with", [("apikey", "API key (recommended)"),
                                              ("password", "username and password")], "apikey")
                if how == "apikey":
                    s["accounts"].append({"auth": "apikey", "api_key": ask("Silo API key", secret=True)})
                else:
                    s["accounts"].append({"auth": "password", "username": ask("Username"),
                                          "password": ask("Password", secret=True)})
                if not ask_yes("Add another Silo account (other household members)?", False):
                    break
        try:
            b = make_backend("test", s, prompt_pin)
            ok(f"connected: {b.test()}")
            break
        except (ApiError, KeyError, TypeError) as e:
            err(f"connection failed: {e}")
            if not ask_yes("Try again?", True):
                return None
    default = typ if typ not in cfg.servers else f"{typ}{len(cfg.servers) + 1}"
    name = ask("Name for this server", default)
    cfg.servers[name] = s
    return name


def pick_server(cfg, prompt, exclude=None, role=""):
    names = [n for n in cfg.servers if n != exclude]
    opts = [(n, f"{n}  {dim(cfg.servers[n]['type'] + ', ' + cfg.servers[n]['url'])}") for n in names]
    opts.append(("__new__", "add a new server"))
    while True:
        if len(opts) == 1:
            choice = "__new__"
        else:
            choice = choose(prompt, opts, opts[0][0] if opts[0][0] != "__new__" else None)
        if choice != "__new__":
            return choice
        name = wizard_server(cfg, role)
        if name:
            return name
        if len(opts) == 1:
            raise Abort()


def suggest(src_user, dst_users):
    a = norm_title(src_user["name"])
    for d in dst_users:
        parts = [norm_title(x) for x in re.split(r"\s*/\s*|#", d["name"].replace(" (PIN)", ""))]
        if a and a in parts:
            return d["id"]
    return None


def wizard_mapping(src, dst, saved):
    src_users, dst_users = src.users(), dst.users()
    dst_names = {d["id"]: d["name"] for d in dst_users}
    mapping = {}
    for u in src_users:
        if u["id"] in saved and (saved[u["id"]] in dst_names or saved[u["id"]] is None):
            mapping[u["id"]] = saved[u["id"]]
        else:
            mapping[u["id"]] = suggest(u, dst_users)
    while True:
        info(bold(f"\nUser mapping  {src.name} → {dst.name}"))
        for i, u in enumerate(src_users, 1):
            t = mapping.get(u["id"])
            target = green(dst_names[t]) if t else dim("(skip)")
            info(f"  {cyan(str(i)):>3}) {u['name']:<28} → {target}")
        val = ask("Number to change a mapping, Enter to accept", default="", allow_empty=True)
        if not val:
            break
        if not val.isdigit() or not 1 <= int(val) <= len(src_users):
            continue
        u = src_users[int(val) - 1]
        opts = [(None, dim("skip this user"))] + [(d["id"], d["name"]) for d in dst_users]
        mapping[u["id"]] = choose(f"Target for {u['name']}", opts, mapping.get(u["id"]))
    names = {u["id"]: u["name"] for u in src_users}
    names.update(dst_names)
    return mapping, names


def wizard_options(saved):
    o = dict({"played": True, "progress": True, "favorites": True,
              "mode": "additive", "title_fallback": True}, **(saved or {}))
    info(bold("\nWhat to sync"))
    o["played"] = ask_yes("Watched / unwatched", o["played"])
    o["progress"] = ask_yes("Resume positions", o["progress"])
    o["favorites"] = ask_yes("Favorites", o["favorites"])
    info(bold("\nHow to handle differences"))
    o["mode"] = choose("Mode", [
        ("additive", "additive: only add watched/favorites/progress on the target, never remove (safe)"),
        ("mirror", "mirror: make matched items on the target equal to the source (can un-watch!)")],
        o["mode"])
    o["title_fallback"] = ask_yes("Match movies by title + year when they have no shared provider ID",
                                  o["title_fallback"])
    return o


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def run_sync(cfg, args, interactive):
    sync = cfg.sync
    if interactive:
        info(bold("\nSource") + dim("  (where the watch state is read)"))
        src_name = pick_server(cfg, "Source server", role="source")
        info(bold("\nTarget") + dim("  (where the watch state is written)"))
        dst_name = pick_server(cfg, "Target server", exclude=src_name, role="target")
    else:
        src_name, dst_name = sync.get("source"), sync.get("target")
        if not src_name or not dst_name:
            raise SystemExit("No saved sync. Run without arguments once to set it up.")
    src = make_backend(src_name, cfg.servers[src_name], prompt_pin if interactive else None)
    dst = make_backend(dst_name, cfg.servers[dst_name], prompt_pin if interactive else None)
    if dst.type != "silo":
        warn(f"Writing to {dst.type} is experimental. A backup is taken first; check a few items afterwards.")

    info(dim(f"\nconnecting to {src.label} ..."))
    info("  " + src.test())
    info(dim(f"connecting to {dst.label} ..."))
    info("  " + dst.test())

    pair_key = f"{src_name}->{dst_name}"
    saved_map = (sync.get("mappings") or {}).get(pair_key, {})
    if interactive:
        mapping, names = wizard_mapping(src, dst, saved_map)
        opts = wizard_options(sync.get("options"))
    else:
        mapping = saved_map
        names = {u["id"]: u["name"] for u in src.users() + dst.users()}
        opts = sync.get("options") or {}
    pairs = [(s, d) for s, d in mapping.items() if d]
    if not pairs:
        warn("No users are mapped; nothing to do.")
        return

    if interactive and ask_yes(f"\nSave server, mapping and options to {os.path.basename(cfg.path)}"
                               " (API keys included, file is made private)?", True):
        sync["source"], sync["target"] = src_name, dst_name
        sync.setdefault("mappings", {})[pair_key] = mapping
        sync["options"] = opts
        cfg.save()
        ok(f"saved {cfg.path}")

    # ---- plan
    info(bold("\nReading watch state and planning (nothing is written yet)"))
    plans, report = [], {"created": now_iso(), "source": src.label, "target": dst.label,
                         "options": opts, "pairs": []}
    for s_uid, d_uid in pairs:
        info(cyan(f"\n{names.get(s_uid, s_uid)} → {names.get(d_uid, d_uid)}"))
        try:
            s_cat, s_state = src.catalog(s_uid), src.state(s_uid)
            d_cat, d_state = dst.catalog(d_uid), dst.state(d_uid)
        except ApiError as e:
            err(f"skipped: {e}")
            continue
        changes, rep = plan_sync(s_cat, s_state, d_cat, d_state, opts)
        info(f"  source items with state: {rep['source_with_state']}, "
             f"matched: {rep['matched_targets']}, not on target: {len(rep['unmatched'])}"
             + (f", matched by title: {rep['matched_by_title']}" if rep["matched_by_title"] else ""))
        info(f"  planned: {bold(summarize(changes))}")
        plans.append((s_uid, d_uid, changes))
        report["pairs"].append({"source_user": names.get(s_uid, s_uid), "target_user": names.get(d_uid, d_uid),
                                "changes": changes, **rep})

    rpath = write_json(os.path.join(cfg.data_dir, "reports", f"{stamp()}_plan.json"), report)
    info(dim(f"\nfull plan incl. unmatched titles: {rpath}"))
    total = sum(len(c) for _, _, c in plans)
    if not total:
        ok("Everything is already in sync.")
        return
    if args.dry_run:
        info("Dry run: nothing written.")
        return

    if interactive:
        while True:
            a = choose(f"{total} change(s) on {dst.name}. What now?",
                       [("apply", "back up the target, then apply"),
                        ("show", "show the changes"),
                        ("quit", "quit without writing")], "apply")
            if a == "show":
                for s_uid, d_uid, changes in plans:
                    info(cyan(f"\n{names.get(d_uid, d_uid)}"))
                    for ch in changes[:200]:
                        info("  " + describe(ch))
                    if len(changes) > 200:
                        info(dim(f"  ... {len(changes) - 200} more in {rpath}"))
                continue
            if a == "quit":
                return
            break
    elif not args.yes:
        raise SystemExit("Add --yes to apply without asking, or --dry-run to only plan.")

    # ---- backup, then apply
    if args.no_backup:
        warn("--no-backup: skipping the backup")
        bpath = None
    else:
        info(bold("\nBacking up the target first"))
        bpath = take_backup(cfg, dst, [d for _, d, c in plans if c], "before-sync", names)

    info(bold("\nApplying"))
    all_errors = []
    for s_uid, d_uid, changes in plans:
        if not changes:
            continue
        prog = Progress(names.get(d_uid, d_uid), len(changes))
        errors = dst.apply(d_uid, changes, prog)
        prog.done(red(f"{len(errors)} error(s)") if errors else green("done"))
        all_errors += [f"{names.get(d_uid, d_uid)}: {e}" for e in errors]

    report["backup"] = bpath
    report["errors"] = all_errors
    rpath = write_json(os.path.join(cfg.data_dir, "reports", f"{stamp()}_sync.json"), report)
    if all_errors:
        warn(f"{len(all_errors)} change(s) failed, e.g.:")
        for e in all_errors[:10]:
            info("  " + e)
        info(dim(f"all errors: {rpath}"))
    ok(f"sync finished ({total - len(all_errors)} of {total} applied)")
    if bpath:
        info(dim(f"to undo: python3 {os.path.basename(sys.argv[0])} restore \"{bpath}\""))


def run_backup(cfg, args, interactive):
    if interactive:
        name = pick_server(cfg, "Server to back up")
    else:
        name = args.server or cfg.sync.get("target")
        if not name or name not in cfg.servers:
            raise SystemExit(f"Unknown server. Saved servers: {', '.join(cfg.servers) or '(none)'}")
    b = make_backend(name, cfg.servers[name], prompt_pin if interactive else None)
    info("  " + b.test())
    users = b.users()
    names = {u["id"]: u["name"] for u in users}
    chosen = [u["id"] for u in users]
    if interactive and not ask_yes(f"Back up all {len(users)} user(s)?", True):
        chosen = [u["id"] for u in users if ask_yes(f"  {u['name']}", True)]
    take_backup(cfg, b, chosen, "manual", names)


def run_restore(cfg, args, interactive):
    if args.file:
        with open(args.file, encoding="utf-8") as f:
            doc = json.load(f)
        path = args.file
    else:
        backups = list_backups(cfg)
        if not backups:
            raise SystemExit(f"No backups in {os.path.join(cfg.data_dir, 'backups')}")
        if not interactive:
            raise SystemExit("Name the backup file: restore <file>")
        opts = [(i, f"{os.path.basename(p)}  {dim(str(len(d['users'])) + ' user(s)')}")
                for i, (p, d) in enumerate(backups[:30])]
        idx = choose("Backup to restore", opts, 0)
        path, doc = backups[idx]

    srv = doc["server"]
    name = next((n for n, s in cfg.servers.items()
                 if s["url"].rstrip("/") == srv["url"].rstrip("/") and s["type"] == srv["type"]), None)
    if not name:
        raise SystemExit(f"The backup is from {srv['type']} {srv['url']}, which is not in {cfg.path}. "
                         "Add that server first (menu: manage servers).")
    b = make_backend(name, cfg.servers[name], prompt_pin if interactive else None)
    info(f"  {b.test()}")
    users = list(doc["users"].items())
    if interactive and len(users) > 1 and not ask_yes(f"Restore all {len(users)} user(s)?", True):
        users = [(u, e) for u, e in users if ask_yes(f"  {e['name']}", True)]

    plans = []
    for uid, entry in users:
        info(cyan(f"\n{entry['name']}"))
        try:
            cat, cur = b.catalog(uid), b.state(uid)
        except ApiError as e:
            err(f"skipped: {e}")
            continue
        changes = plan_restore(entry["state"], cur, cat)
        info(f"  to restore: {bold(summarize(changes))}")
        plans.append((uid, entry["name"], changes))
    total = sum(len(c) for _, _, c in plans)
    if not total:
        ok("The server already matches the backup.")
        return
    if args.dry_run:
        for _, n, changes in plans:
            for ch in changes[:50]:
                info("  " + describe(ch))
        info("Dry run: nothing written.")
        return
    if interactive:
        if ask_yes("Show the changes first?", False):
            for _, n, changes in plans:
                info(cyan(n))
                for ch in changes[:200]:
                    info("  " + describe(ch))
        if not ask_yes(f"Restore {total} change(s) on {name}? The current state is backed up first.", False):
            return
    elif not args.yes:
        raise SystemExit("Add --yes to restore without asking, or --dry-run to only look.")

    take_backup(cfg, b, [u for u, _, c in plans if c], "before-restore",
                {u: n for u, n, _ in plans})
    errors = []
    for uid, n, changes in plans:
        if not changes:
            continue
        prog = Progress(n, len(changes))
        e = b.apply(uid, changes, prog)
        prog.done(red(f"{len(e)} error(s)") if e else green("done"))
        errors += [f"{n}: {x}" for x in e]
    for e in errors[:10]:
        info("  " + e)
    if b.type == "silo":
        info(dim("Note: Silo keeps watch history; restored un-watches no longer count as watched, "
                 "and re-marked items get today's date."))
    ok(f"restore finished ({total - len(errors)} of {total} applied) from {path}")


def run_servers(cfg):
    while True:
        info(bold("\nServers") + dim(f"  ({cfg.path})"))
        for n, s in cfg.servers.items():
            extra = f", {len(s.get('accounts', []))} account(s)" if s["type"] == "silo" else ""
            info(f"  {n:<14} {s['type']:<9} {s['url']}{extra}")
        if not cfg.servers:
            info(dim("  (none yet)"))
        a = choose("Action", [("add", "add a server"), ("test", "test connections"),
                              ("remove", "remove a server"), ("back", "back")], "back")
        if a == "add":
            if wizard_server(cfg):
                cfg.save()
        elif a == "test":
            for n, s in cfg.servers.items():
                try:
                    ok(f"{n}: {make_backend(n, s, prompt_pin).test()}")
                except (ApiError, KeyError) as e:
                    err(f"{n}: {e}")
        elif a == "remove" and cfg.servers:
            n = choose("Remove which", [(n, n) for n in cfg.servers])
            if ask_yes(f"Remove {n}?", False):
                del cfg.servers[n]
                cfg.save()
        else:
            return


def menu(cfg, args):
    info(bold(f"watchsync {VERSION}") + dim("  Jellyfin / Emby ⇄ Silo watch-state sync"))
    info(dim(f"config: {cfg.path}" + ("" if os.path.exists(cfg.path) else " (new)")))
    while True:
        info("")
        a = choose("What do you want to do", [
            ("sync", "sync watch state"),
            ("backup", "back up watch state"),
            ("restore", "restore a backup"),
            ("servers", "manage servers"),
            ("quit", "quit")], "sync")
        try:
            if a == "sync":
                run_sync(cfg, args, True)
            elif a == "backup":
                run_backup(cfg, args, True)
            elif a == "restore":
                args.file = None
                run_restore(cfg, args, True)
            elif a == "servers":
                run_servers(cfg)
            else:
                return
        except ApiError as e:
            err(str(e))
        except Abort:
            info("")


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="watchsync",
        description="Sync watch state between Jellyfin/Emby and Silo. Without a command: interactive menu.")
    p.add_argument("-c", "--config", default=os.environ.get("WATCHSYNC_CONFIG", DEFAULT_CONFIG),
                   help=f"config file (default: ./{DEFAULT_CONFIG})")
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("sync", help="run the saved sync")
    s.add_argument("--dry-run", action="store_true", help="plan only, write nothing")
    s.add_argument("--yes", action="store_true", help="apply without asking")
    s.add_argument("--no-backup", action="store_true", help="skip the automatic backup (not recommended)")
    s.add_argument("-i", "--interactive", action="store_true", help="ask for servers, mapping and options")
    b = sub.add_parser("backup", help="back up all users of a saved server")
    b.add_argument("server", nargs="?", help="server name (default: the sync target)")
    r = sub.add_parser("restore", help="restore a backup")
    r.add_argument("file", nargs="?", help="backup .json (default: choose from a list)")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--yes", action="store_true")
    args = p.parse_args(argv)
    for attr in ("dry_run", "yes", "no_backup", "interactive", "file", "server"):
        if not hasattr(args, attr):
            setattr(args, attr, None)

    cfg = Config(args.config)
    try:
        if args.cmd is None:
            if not sys.stdin.isatty():
                raise SystemExit("No terminal: use a command, e.g. 'sync --yes'.")
            menu(cfg, args)
        elif args.cmd == "sync":
            run_sync(cfg, args, bool(args.interactive))
        elif args.cmd == "backup":
            run_backup(cfg, args, False)
        elif args.cmd == "restore":
            run_restore(cfg, args, sys.stdin.isatty() and not args.yes)
    except (KeyboardInterrupt, Abort):
        print("\naborted")
        return 130
    except ApiError as e:
        err(str(e))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
