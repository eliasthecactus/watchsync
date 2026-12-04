#!/usr/bin/env python3
"""
End-to-end smoke test against the mock servers: sync, re-run, restore, mirror,
reverse direction, and the legacy (Emby-style) routes.

    python3 dev/smoke_test.py

Exits non-zero on the first failed check. Uses free ports and a temporary folder.
"""
import contextlib
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ws = load("watchsync", os.path.join(ROOT, "watchsync.py"))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get(url):
    with urllib.request.urlopen(url) as r:
        return json.loads(r.read())


def run(cfg_path, *argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = ws.main(["-c", cfg_path, *argv])
    text = out.getvalue()
    if code != 0:
        print(text)
        raise SystemExit(f"FAIL: watchsync {' '.join(argv)} exited {code}")
    return text


def check(cond, msg):
    print(("  ok    " if cond else "  FAIL  ") + msg)
    if not cond:
        raise SystemExit(1)


def silo_summary(port):
    st = get(f"http://127.0.0.1:{port}/__state")
    return {p: {"fav": sorted(s["favorites"]),
                "progress": {k: (v["completed"], round(v.get("position", 0)))
                             for k, v in s["progress"].items() if v["completed"] or v.get("position")}}
            for p, s in st.items()}


def scenario(legacy):
    jf, silo = free_port(), free_port()
    args = [sys.executable, os.path.join(HERE, "mock_servers.py"),
            "--jellyfin-port", str(jf), "--silo-port", str(silo)] + (["--legacy"] if legacy else [])
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL)
    try:
        deadline = time.time() + 60          # cold CI runners can be slow to start Python
        while True:
            try:
                get(f"http://127.0.0.1:{silo}/__state")
                get(f"http://127.0.0.1:{jf}/__state")
                break
            except OSError:
                if time.time() > deadline or proc.poll() is not None:
                    raise SystemExit("FAIL: mock servers did not start")
                time.sleep(0.2)
        tmp = tempfile.mkdtemp(prefix="watchsync-test-")
        cfg_path = os.path.join(tmp, "watchsync.json")
        silo_acc = ({"auth": "password", "username": "alice", "password": "pw"} if legacy
                    else {"auth": "apikey", "api_key": "sa_test"})
        cfg = {"servers": {
            "jf": {"type": "emby" if legacy else "jellyfin", "url": f"http://127.0.0.1:{jf}", "api_key": "jf_test"},
            "silo": {"type": "silo", "url": f"http://127.0.0.1:{silo}", "accounts": [silo_acc],
                     "pins": {"alice#2": "1234"}}},
            "sync": {"source": "jf", "target": "silo", "options": {"mode": "additive"},
                     "mappings": {"jf->silo": {"u-alice": "alice#1", "u-bob": "alice#2"},
                                  "silo->jf": {"alice#1": "u-alice", "alice#2": "u-bob"}}}}
        json.dump(cfg, open(cfg_path, "w"))
        before = silo_summary(silo)

        print(f"\n{'legacy routes, password + PIN' if legacy else 'modern routes, API key'}")
        out = run(cfg_path, "sync", "--dry-run")
        check("3 watched, 2 position, 1 favorite" in out, "plan for alice")
        check(silo_summary(silo) == before, "dry run wrote nothing")

        run(cfg_path, "sync", "--yes")
        s = silo_summary(silo)
        p1 = s["1"]["progress"]
        check(p1.get("movie:heat-1995") == (True, 0), "duplicate Heat copies -> watched")
        check(p1.get("movie:inception-2010") == (False, 1800), "Inception resume (matched by IMDb)")
        check(p1.get("movie:obscure-2001") == (True, 0), "title + year fallback")
        check(p1.get("episode:severance-s01e01") == (True, 0), "episode by series TVDB + SxxEyy")
        check(p1.get("episode:severance-s01e02") == (False, 600), "episode resume")
        check(s["1"]["fav"] == ["series:severance"], "series favorite")
        check(s["2"]["fav"] == ["movie:heat-1995"], "second profile favorite")

        check("Everything is already in sync" in run(cfg_path, "sync", "--dry-run"), "re-run is a no-op")

        backups = sorted(f for f in os.listdir(os.path.join(tmp, "watchsync-data", "backups"))
                         if f.endswith("before-sync.json"))
        check(len(backups) == 1, "backup taken before sync")
        run(cfg_path, "restore", os.path.join(tmp, "watchsync-data", "backups", backups[0]), "--yes")
        check(silo_summary(silo) == before, "restore returns Silo to its original state")

        # mirror: Silo has an extra watched episode the source doesn't
        run(cfg_path, "sync", "--yes")
        req = urllib.request.Request(f"http://127.0.0.1:{silo}/api/v2/watched/episode:severance-s01e03",
                                     method="POST", headers={"Authorization": "Bearer sa_test", "X-Profile-Id": "1"})
        urllib.request.urlopen(req).read()
        d = json.load(open(cfg_path))
        d["sync"]["options"]["mode"] = "mirror"
        json.dump(d, open(cfg_path, "w"))
        check("planned: 1 unwatched" in run(cfg_path, "sync", "--dry-run"), "mirror plans the un-watch")

        # reverse: Silo -> Jellyfin/Emby picks up the extra episode
        d["sync"].update(source="silo", target="jf", options={"mode": "additive"})
        json.dump(d, open(cfg_path, "w"))
        run(cfg_path, "sync", "--yes")
        jst = get(f"http://127.0.0.1:{jf}/__state")
        check(jst["u-alice"].get("e-sev-3", {}).get("Played") is True, "reverse sync marks episode watched")
    finally:
        proc.terminate()
        proc.wait()


if __name__ == "__main__":
    scenario(legacy=False)
    scenario(legacy=True)
    print("\nall checks passed")
