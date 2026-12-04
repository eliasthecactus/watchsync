#!/usr/bin/env python3
"""
Mock Jellyfin (or Emby) and Silo servers for testing watchsync without real servers.

    python3 dev/mock_servers.py              Jellyfin on :18096, Silo on :18080
    python3 dev/mock_servers.py --legacy     Jellyfin answers only the old /Users/{id}/... routes (like Emby)

Jellyfin API key: jf_test     Silo API key: sa_test (account "alice", profiles 1 Alice, 2 Bob)
State lives in memory; GET /__state on either port dumps it.
"""
import argparse
import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

T = 10_000_000

# ---------------------------------------------------------------- Jellyfin data
JF_USERS = [{"Id": "u-alice", "Name": "alice"}, {"Id": "u-bob", "Name": "Bob"}]
JF_ITEMS = [
    {"Id": "m-heat", "Type": "Movie", "Name": "Heat", "ProductionYear": 1995,
     "ProviderIds": {"Tmdb": "949", "Imdb": "tt0113277"}, "RunTimeTicks": 10200 * T},
    {"Id": "m-heat-4k", "Type": "Movie", "Name": "Heat", "ProductionYear": 1995,
     "ProviderIds": {"Tmdb": "949"}, "RunTimeTicks": 10200 * T},
    {"Id": "m-inception", "Type": "Movie", "Name": "Inception", "ProductionYear": 2010,
     "ProviderIds": {"Tmdb": "27205", "Imdb": "tt1375666"}, "RunTimeTicks": 8880 * T},
    {"Id": "m-obscure", "Type": "Movie", "Name": "The Obscure Film", "ProductionYear": 2001,
     "ProviderIds": {}, "RunTimeTicks": 5400 * T},
    {"Id": "m-missing", "Type": "Movie", "Name": "Not On Silo", "ProductionYear": 2020,
     "ProviderIds": {"Tmdb": "999999"}, "RunTimeTicks": 6000 * T},
    {"Id": "s-sev", "Type": "Series", "Name": "Severance", "ProductionYear": 2022,
     "ProviderIds": {"Tvdb": "371980", "Tmdb": "95396"}},
] + [
    {"Id": f"e-sev-{n}", "Type": "Episode", "Name": f"Episode {n}", "SeriesId": "s-sev",
     "SeriesName": "Severance", "ParentIndexNumber": 1, "IndexNumber": n,
     "ProviderIds": {"Tvdb": str(8000000 + n)}, "RunTimeTicks": 3300 * T}
    for n in (1, 2, 3)
]


def ud(played=False, pos=0, fav=False, last=None):
    return {"Played": played, "PlaybackPositionTicks": pos * T, "IsFavorite": fav,
            "PlayCount": 1 if played else 0, "LastPlayedDate": last}


JF_STATE = {
    "u-alice": {
        "m-heat": ud(True, last="2024-03-01T20:00:00.0000000Z"),
        "m-inception": ud(False, 1800, last="2026-11-30T21:00:00.1234567Z"),
        "m-obscure": ud(True, last="2023-01-01T10:00:00Z"),
        "m-missing": ud(True, last="2023-01-01T10:00:00Z"),
        "s-sev": ud(fav=True),
        "e-sev-1": ud(True, last="2025-01-01T10:00:00Z"),
        "e-sev-2": ud(False, 600, last="2025-01-02T10:00:00Z"),
    },
    "u-bob": {"m-heat": ud(fav=True)},
}

# ---------------------------------------------------------------- Silo data
SILO_PROFILES = [{"id": "1", "name": "Alice", "is_primary": True, "has_pin": False},
                 {"id": "2", "name": "Bob", "is_primary": False, "has_pin": True}]
SILO_CATALOG = [
    {"content_id": "movie:heat-1995", "type": "movie", "title": "Heat", "year": 1995,
     "tmdb_id": "949", "duration_seconds": 10200},
    {"content_id": "movie:inception-2010", "type": "movie", "title": "Inception", "year": 2010,
     "imdb_id": "tt1375666", "runtime": 148},
    {"content_id": "movie:obscure-2001", "type": "movie", "title": "Obscure Film", "year": 2001},
    {"content_id": "series:severance", "type": "series", "title": "Severance", "year": 2022,
     "tvdb_id": "371980"},
] + [
    {"content_id": f"episode:severance-s01e0{n}", "type": "episode", "title": f"Ep {n}",
     "series_id": "series:severance", "series_title": "Severance",
     "season_number": 1, "episode_number": n, "runtime": 55}
    for n in (1, 2, 3)
]
SILO_STATE = {"1": {"progress": {"movie:inception-2010": {"position": 100, "completed": False,
                                                           "updated_at": "2026-01-01T00:00:00.000Z"}},
                    "favorites": set()},
              "2": {"progress": {}, "favorites": set()}}
LOCK = threading.Lock()


class Base(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        if self.server.verbose:
            super().log_message(fmt, *a)

    def send(self, code, obj=None):
        body = b"" if obj is None else json.dumps(obj, default=list).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n)) if n else None

    def parts(self):
        u = urllib.parse.urlsplit(self.path)
        return urllib.parse.unquote(u.path), {k: v[-1] for k, v in urllib.parse.parse_qs(u.query).items()}

    def do_GET(self): self.route("GET")
    def do_POST(self): self.route("POST")
    def do_PUT(self): self.route("PUT")
    def do_DELETE(self): self.route("DELETE")


class Jellyfin(Base):
    def route(self, m):
        path, qs = self.parts()
        if path == "/__state":
            return self.send(200, JF_STATE)
        if self.headers.get("X-Emby-Token") != "jf_test":
            return self.send(401, {"error": "bad token"})
        legacy = self.server.legacy
        with LOCK:
            if m == "GET" and path == "/System/Info":
                return self.send(200, {"ServerName": "mockfin", "Version": "10.10.7",
                                       "ProductName": "Jellyfin Server"})
            if m == "GET" and path == "/Users":
                return self.send(200, JF_USERS)
            uid = None
            mm = re.match(r"^/Users/([^/]+)(/.*)$", path)
            if mm:
                uid, path = mm.group(1), mm.group(2)
            elif not legacy:
                uid = qs.get("userId")
            else:
                return self.send(404, {"error": "no such route"})
            if uid not in JF_STATE:
                return self.send(404, {"error": f"user {uid}"})
            st = JF_STATE[uid]
            if m == "GET" and path == "/Items":
                start, limit = int(qs.get("StartIndex", 0)), int(qs.get("Limit", 100))
                types = qs.get("IncludeItemTypes", "").split(",")
                items = [dict(i, UserData=st.get(i["Id"], ud())) for i in JF_ITEMS if i["Type"] in types]
                return self.send(200, {"Items": items[start:start + limit], "TotalRecordCount": len(items)})
            mm = re.match(r"^/(?:UserPlayedItems|PlayedItems)/(.+)$", path)
            if mm:
                d = st.setdefault(mm.group(1), ud())
                d["Played"] = m == "POST"
                d["PlaybackPositionTicks"] = 0
                if m == "POST":
                    d["LastPlayedDate"] = qs.get("datePlayed") or qs.get("DatePlayed")
                return self.send(200, d)
            mm = re.match(r"^/(?:UserFavoriteItems|FavoriteItems)/(.+)$", path)
            if mm:
                st.setdefault(mm.group(1), ud())["IsFavorite"] = m == "POST"
                return self.send(200, st[mm.group(1)])
            mm = re.match(r"^/(?:UserItems|Items)/(.+)/UserData$", path)
            if mm and m == "POST":
                st.setdefault(mm.group(1), ud()).update(self.body())
                return self.send(200, st[mm.group(1)])
        self.send(404, {"error": "no such route"})


class Silo(Base):
    def route(self, m):
        path, qs = self.parts()
        if path == "/__state":
            return self.send(200, SILO_STATE)
        if path == "/api/v2/auth/login" and m == "POST":
            b = self.body()
            if b == {"username": "alice", "password": "pw"}:
                return self.send(200, {"access_token": "jwt-alice", "expires_in": 3600})
            return self.send(401, {"title": "bad credentials"})
        if self.headers.get("Authorization") not in ("Bearer sa_test", "Bearer jwt-alice"):
            return self.send(401, {"title": "unauthorized"})
        is_key = self.headers["Authorization"] == "Bearer sa_test"
        with LOCK:
            if path == "/api/v2/account/me":
                return self.send(200, {"id": "1", "username": "alice", "role": "admin"})
            if path == "/api/v2/profiles":
                return self.send(200, {"items": SILO_PROFILES})
            mm = re.match(r"^/api/v2/profiles/(\d+)/verify-pin$", path)
            if mm:
                if self.body() == {"pin": "1234"}:
                    return self.send(200, {"valid": True, "profile_token": f"pvt_{mm.group(1)}"})
                return self.send(403, {"title": "wrong pin"})
            pid = self.headers.get("X-Profile-Id")
            if pid not in SILO_STATE:
                return self.send(422, {"title": "profile header required"})
            prof = next(p for p in SILO_PROFILES if p["id"] == pid)
            if prof["has_pin"] and not is_key and self.headers.get("X-Profile-Token") != f"pvt_{pid}":
                return self.send(403, {"title": "profile_verification_required"})
            st = SILO_STATE[pid]
            known = {c["content_id"] for c in SILO_CATALOG}
            if m == "GET" and path == "/api/v2/catalog":
                items = [c for c in SILO_CATALOG if c["type"] == qs.get("type")]
                off = int(qs.get("cursor") or 0)
                page = items[off:off + 2]   # tiny pages to exercise cursors
                more = off + 2 < len(items)
                return self.send(200, {"items": page, "page": {"has_more": more,
                                       **({"next_cursor": str(off + 2)} if more else {})},
                                       "total": len(items), "total_exact": True, "window_cursor": "x"})
            if m == "GET" and path == "/api/v2/progress":
                return self.send(200, {"items": [
                    {"media_item_id": k, "position_seconds": v["position"], "duration_seconds": 0,
                     "completed": v["completed"], "updated_at": v["updated_at"]}
                    for k, v in st["progress"].items()], "page": {"has_more": False}})
            if m == "GET" and path == "/api/v2/favorites":
                return self.send(200, {"items": [{"content_id": f} for f in st["favorites"]],
                                       "page": {"has_more": False}})
            if m == "GET" and path == "/api/v2/profile/export":
                return self.send(200, {"format": "silo-profile-export", "version": 2,
                                       "profile_name": prof["name"], "data": {}, "items": []})
            mm = re.match(r"^/api/v2/watched/(.+)$", path)
            if mm:
                cid = mm.group(1)
                if cid not in known:
                    return self.send(404, {"title": "not found"})
                st["progress"][cid] = {"position": 0, "completed": m == "POST",
                                       "updated_at": "2026-12-05T12:00:00.000Z"}
                return self.send(204)
            mm = re.match(r"^/api/v2/favorites/(.+)$", path)
            if mm:
                (st["favorites"].add if m == "PUT" else st["favorites"].discard)(mm.group(1))
                return self.send(204)
            mm = re.match(r"^/api/v2/progress/(.+)/position$", path)
            if mm and m == "DELETE":
                if mm.group(1) in st["progress"]:
                    st["progress"][mm.group(1)]["position"] = 0
                return self.send(204)
            if path == "/api/v2/sync/progress" and m == "POST":
                out = []
                for i, it in enumerate(self.body()["items"]):
                    cid = it["media_item_id"]
                    if cid not in known:
                        out.append({"index": i, "media_item_id": cid, "status": "failure",
                                    "failure": {"status": 404, "detail": "not found"}})
                        continue
                    e = st["progress"].setdefault(cid, {"completed": False})
                    e.update(position=it["position_ms"] / 1000, updated_at="2026-12-05T12:00:00.000Z")
                    out.append({"index": i, "media_item_id": cid, "status": "success"})
                return self.send(200, {"items": out, "summary": {"total": len(out)}})
        self.send(404, {"title": "no such route"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--jellyfin-port", type=int, default=18096)
    ap.add_argument("--silo-port", type=int, default=18080)
    ap.add_argument("--legacy", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    servers = []
    for handler, port in ((Jellyfin, a.jellyfin_port), (Silo, a.silo_port)):
        s = ThreadingHTTPServer(("127.0.0.1", port), handler)
        s.legacy, s.verbose = a.legacy, a.verbose
        servers.append(s)
        threading.Thread(target=s.serve_forever, daemon=True).start()
    print(f"mock Jellyfin on http://127.0.0.1:{a.jellyfin_port}  (key jf_test{', legacy routes' if a.legacy else ''})")
    print(f"mock Silo     on http://127.0.0.1:{a.silo_port}  (key sa_test, or alice/pw; Bob's PIN 1234)")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
