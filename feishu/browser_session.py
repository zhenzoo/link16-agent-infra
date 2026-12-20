from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


def target(site):
    u = urlsplit(site)
    host = u.hostname or ""
    if (u.scheme != "https" or u.netloc != host or u.query or u.fragment
            or not re.fullmatch(r"(?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,63}", host)
            or not re.fullmatch(r"[/a-zA-Z0-9_-]*", u.path)
            or site != "https://" + host + u.path):
        raise ValueError("Use an exact HTTPS site or public landing path without parameters")
    return "https://" + host + (u.path or "/")


@dataclass(frozen=True)
class Profile:
    family: str
    executable: Path
    directory: Path
    firefox: bool = False

    def launch(self, landing):
        site = target(landing)
        args = (["-profile", str(self.directory), "-new-window", site] if self.firefox
                else ["--profile-directory=" + self.directory.name, "--new-window", site])
        subprocess.Popen([str(self.executable), *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def activity(self, landing):
        url = target(landing)
        table, field, filename = ("moz_places", "last_visit_date", "places.sqlite") if self.firefox else ("urls", "last_visit_time", "History")
        db = self.directory / filename
        if not db.is_file() or db.is_symlink():
            return 0, 0
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as cx:
                cx.execute("PRAGMA trusted_schema=OFF")
                last, hits = cx.execute(
                    f"SELECT max({field}),sum(visit_count) FROM {table} WHERE url GLOB ?",
                    (url + "*",),
                ).fetchone()
                return (max(0, int(last) - (0 if self.firefox else 11644473600000000)) if last else 0, int(hits or 0))
        except (sqlite3.Error, OSError, ValueError):
            return 0, 0


def profiles():
    home = Path.home()
    for label, win, exe, linux, mac in (
        ("Chrome", "Google/Chrome", "chrome", "google-chrome", "Google Chrome"),
        ("Edge", "Microsoft/Edge", "msedge", "microsoft-edge", "Microsoft Edge"),
        ("Brave", "BraveSoftware/Brave-Browser", "brave", "brave-browser", "Brave Browser"),
        ("Chromium", "Chromium", "chrome", "chromium", "Chromium"),
        ("Firefox", "Mozilla Firefox", "firefox", "firefox", "Firefox"),
    ):
        firefox = label == "Firefox"
        if os.name == "nt":
            roots = [Path(os.environ[key]) for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA") if key in os.environ]
            binary = next((p for base in roots if (p := base / win / ("" if firefox else "Application") / (exe + ".exe")).is_file()), None)
            base = Path(os.environ["APPDATA"]) / "Mozilla/Firefox" if firefox else Path(os.environ["LOCALAPPDATA"]) / win / "User Data"
        elif sys.platform == "darwin":
            binary = Path("/Applications") / (mac + ".app") / "Contents/MacOS" / ("firefox" if firefox else mac)
            base = home / "Library/Application Support" / ("Firefox" if firefox else mac if label == "Edge" else win)
        else:
            binary = shutil.which(linux)
            base = home / (".mozilla/firefox" if firefox else ".config/" + (win if label == "Brave" else linux))
        if not binary or not Path(binary).is_file() or not base.is_dir():
            continue
        if firefox:
            config = configparser.ConfigParser(interpolation=None)
            try:
                config.read(base / "profiles.ini", encoding="utf-8")
                names = [s.get("Path", "") for s in config.values() if s.get("IsRelative") == "1"]
            except (OSError, configparser.Error, UnicodeError):
                continue
        else:
            names = [p.name for p in base.iterdir() if re.fullmatch(r"Default|Profile [0-9]+", p.name)]
        for name in sorted(set(names)):
            path = (base / name).resolve()
            if name and path.is_relative_to(base.resolve()) and path.is_dir() and path != base.resolve():
                yield Profile(label, Path(binary), path, firefox)


def candidates(site, available=None):
    landing = target(site)
    origin = "https://" + urlsplit(landing).hostname + "/"
    rows = []
    for item in profiles() if available is None else available:
        exact = item.activity(landing)
        recent = exact if landing == origin or exact[0] else item.activity(origin)
        rows.append(((bool(exact[0]), *recent), item))
    return sorted(rows, key=lambda r: r[0], reverse=True)


def discover(site, *, launch=False, index=1):
    rows = candidates(site)
    if launch and not 1 <= index <= len(rows):
        return {"ok": False, "error": "no_local_candidate"}
    if launch:
        rows[index - 1][1].launch(site)
    return {"ok": bool(rows), "opened": index if launch else None, "identity_verified": False,
            "candidates": [{"index": i, "browser": item.family, "site_match": bool(key[1])}
                           for i, (key, item) in enumerate(rows, 1)]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("site")
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--index", type=int, default=1)
    args = parser.parse_args()
    try:
        result = discover(args.site, launch=args.open, index=args.index)
    except (ValueError, OSError):
        result = {"ok": False, "error": "invalid_site_or_browser_unavailable"}
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
