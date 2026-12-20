#!/usr/bin/env python3
"""
plex2jellyfin - migrate your Plex setup to Jellyfin.

What it does, using only the official HTTP APIs of both servers:

  1. Libraries: recreates every Plex library in Jellyfin (same name, same
     folder paths, matching library type) or adds missing paths to a
     library that already exists.
  2. Watch state: copies "watched" flags, play counts and last-played dates
     for a given Plex account into a Jellyfin user.
  3. Resume positions: copies "in progress" playback positions so partially
     watched items show up in Jellyfin's Continue Watching at the same spot.

Matching between the two servers is done by file path, so both servers must
see the media under the same paths (or use --path-map).

Requires Python 3.8+ and nothing else (standard library only).

Examples:

  # See what would happen, change nothing
  python3 plex2jellyfin.py --plex-token ABC --jellyfin-api-key XYZ --dry-run

  # Full migration against local servers
  python3 plex2jellyfin.py --plex-token ABC --jellyfin-api-key XYZ

  # Docker: Jellyfin sees the media under /data instead of /media
  python3 plex2jellyfin.py --plex-token ABC --jellyfin-api-key XYZ \\
      --path-map /media=/data

  # Only watch state, no library changes, mark anything >=90% as watched
  python3 plex2jellyfin.py --plex-token ABC --jellyfin-api-key XYZ \\
      --skip-libraries --watched-threshold 90

  # Force a 6 hour library scan interval instead of inheriting Plex's
  python3 plex2jellyfin.py --plex-token ABC --jellyfin-api-key XYZ \\
      --scan-interval 6h
"""

import argparse
import datetime
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

__version__ = "0.2.0"

TICKS_PER_MS = 10_000          # Jellyfin stores 100ns ticks; Plex uses ms
RESUME_TOLERANCE_TICKS = 5 * 10_000_000  # ignore position diffs < 5 seconds

# Plex section type -> Jellyfin collection type
PLEX_TO_JELLYFIN_SECTION = {
    "movie": "movies",
    "show": "tvshows",
    "artist": "music",
    "photo": "photos",
}
# Plex /all "type" filter to list leaf items: episodes for shows, tracks for music
PLEX_LEAF_TYPE = {"show": 4, "artist": 10}
JELLYFIN_ITEM_TYPES = "Movie,Episode,Audio,MusicVideo,Video"


def log(msg):
    print(msg, flush=True)


def warn(msg):
    print(msg, file=sys.stderr, flush=True)


def iso_utc(epoch):
    """Plex epoch seconds -> ISO 8601 UTC string for the Jellyfin API."""
    if not epoch:
        return None
    dt = datetime.datetime.fromtimestamp(int(epoch), datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_duration(value):
    """'30m', '2h', '1d', '45s' or a bare number (hours) -> seconds."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", str(value), re.IGNORECASE)
    if not m:
        raise SystemExit(f"invalid duration {value!r} (use e.g. 30m, 2h, 1d)")
    amount, unit = float(m.group(1)), (m.group(2) or "h").lower()
    return int(amount * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit])


def format_duration(seconds):
    seconds = int(seconds)
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds and seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def http(method, url, headers=None, body=None, timeout=60, insecure=False):
    """Minimal HTTP helper returning (status, bytes). Raises on HTTP errors."""
    req = urllib.request.Request(url, method=method, data=body, headers=headers or {})
    ctx = ssl._create_unverified_context() if insecure else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:400].decode("utf-8", "replace")
        raise SystemExit(f"HTTP {exc.code} for {method} {url}\n{detail}")


class PlexClient:
    def __init__(self, base, token, timeout=60, insecure=False):
        self.base = base.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.insecure = insecure

    def get_xml(self, path, **params):
        params["X-Plex-Token"] = self.token
        url = f"{self.base}{path}?{urllib.parse.urlencode(params)}"
        _, raw = http("GET", url, headers={"Accept": "application/xml"},
                      timeout=self.timeout, insecure=self.insecure)
        return ET.fromstring(raw)

    def sections(self):
        """[{key, title, type, locations: [path, ...]}]"""
        root = self.get_xml("/library/sections")
        out = []
        for d in root.findall("Directory"):
            out.append({
                "key": d.get("key"),
                "title": d.get("title"),
                "type": d.get("type"),
                "locations": [loc.get("path") for loc in d.findall("Location") if loc.get("path")],
            })
        return out

    def prefs(self):
        """Server preferences as {id: value} (e.g. ScheduledLibraryUpdateInterval)."""
        root = self.get_xml("/:/prefs")
        return {s.get("id"): s.get("value") for s in root.findall("Setting")}

    def items(self, section):
        """Leaf media items of a section with their file parts.

        Yields {title, view_count, view_offset_ms, duration_ms,
                last_viewed_at, parts: [(file, duration_ms), ...]}
        """
        params = {}
        leaf = PLEX_LEAF_TYPE.get(section["type"])
        if leaf:
            params["type"] = leaf
        root = self.get_xml(f"/library/sections/{section['key']}/all", **params)
        for el in root:
            parts = []
            for media in el.findall("Media"):
                media_dur = int(media.get("duration") or 0)
                for part in media.findall("Part"):
                    f = part.get("file")
                    if f:
                        parts.append((f, int(part.get("duration") or media_dur or 0)))
            if not parts:
                continue
            yield {
                "title": el.get("title") or "",
                "view_count": int(el.get("viewCount") or 0),
                "view_offset_ms": int(el.get("viewOffset") or 0),
                "duration_ms": int(el.get("duration") or 0),
                "last_viewed_at": int(el.get("lastViewedAt") or 0),
                "parts": parts,
            }


class JellyfinClient:
    def __init__(self, base, api_key, timeout=60, insecure=False):
        self.base = base.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.insecure = insecure

    def request(self, method, path, params=None, body=None):
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        headers = {"Authorization": f'MediaBrowser Token="{self.api_key}"'}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        _, raw = http(method, url, headers=headers, body=data,
                      timeout=self.timeout, insecure=self.insecure)
        return json.loads(raw) if raw else None

    def system_info(self):
        return self.request("GET", "/System/Info")

    def virtual_folders(self):
        return self.request("GET", "/Library/VirtualFolders") or []

    def add_library(self, name, collection_type, paths, refresh):
        self.request("POST", "/Library/VirtualFolders", {
            "name": name,
            "collectionType": collection_type,
            "paths": paths,
            "refreshLibrary": "true" if refresh else "false",
        })

    def add_path(self, library_name, path, refresh):
        self.request("POST", "/Library/VirtualFolders/Paths",
                     {"refreshLibrary": "true" if refresh else "false"},
                     {"Name": library_name, "Path": path})

    def users(self):
        return self.request("GET", "/Users") or []

    def scheduled_tasks(self):
        return self.request("GET", "/ScheduledTasks") or []

    def set_task_triggers(self, task_id, triggers):
        self.request("POST", f"/ScheduledTasks/{task_id}/Triggers", body=triggers)

    def find_user(self, name):
        for u in self.users():
            if (u.get("Name") or "").lower() == name.lower():
                return u
        return None

    def media_items(self, user_id):
        """All media items (with Path and UserData) visible to the user."""
        start, limit = 0, 1000
        while True:
            data = self.request("GET", "/Items", {
                "userId": user_id,
                "recursive": "true",
                "includeItemTypes": JELLYFIN_ITEM_TYPES,
                "fields": "Path",
                "startIndex": start,
                "limit": limit,
            }) or {}
            batch = data.get("Items") or []
            for item in batch:
                yield item
            start += len(batch)
            if not batch or start >= int(data.get("TotalRecordCount") or 0):
                break

    def update_user_data(self, user_id, item_id, payload):
        self.request("POST", f"/UserItems/{item_id}/UserData", {"userId": user_id}, payload)


def normalize_path(path, path_maps):
    """Normalize and optionally translate a path (e.g. /media -> /data)."""
    if not path:
        return None
    p = os.path.normpath(path)
    for src, dst in path_maps:
        src, dst = os.path.normpath(src), os.path.normpath(dst)
        if p == src or p.startswith(src + os.sep):
            return os.path.normpath(dst + p[len(src):])
    return p


def parse_path_maps(values):
    maps = []
    for v in values or []:
        if "=" not in v:
            raise SystemExit(f"--path-map expects FROM=TO, got {v!r}")
        src, dst = v.split("=", 1)
        maps.append((src, dst))
    return maps


# ---------------------------------------------------------------- libraries

def sync_libraries(plex, jf, args):
    log("== Libraries")
    sections = [s for s in plex.sections() if s["type"] in PLEX_TO_JELLYFIN_SECTION]
    existing = {f.get("Name"): f for f in jf.virtual_folders()}
    created = updated_paths = unchanged = 0
    planned = {}

    for sec in sections:
        name = sec["title"]
        ctype = PLEX_TO_JELLYFIN_SECTION[sec["type"]]
        plex_paths = sec["locations"]

        if name in planned and planned[name] != ctype:
            warn(f"  ! two Plex libraries share the name '{name}' with different types; "
                 "skipping the second one - rename it in Plex or Jellyfin first")
            continue
        planned[name] = ctype

        if name not in existing:
            log(f"  + create '{name}' ({ctype}) with {len(plex_paths)} path(s): "
                + ", ".join(plex_paths))
            if not args.dry_run:
                try:
                    jf.add_library(name, ctype, plex_paths, refresh=not args.no_refresh)
                except SystemExit as exc:
                    warn(f"  ! could not create '{name}': {exc}")
                    continue
            created += 1
            continue

        folder = existing[name]
        known = set()
        for info in (folder.get("LibraryOptions") or {}).get("PathInfos") or []:
            if info.get("Path"):
                known.add(os.path.normpath(info["Path"]))
        known.update(os.path.normpath(p) for p in folder.get("Locations") or [])
        missing = [p for p in plex_paths if os.path.normpath(p) not in known]

        if missing:
            for p in missing:
                log(f"  + add path '{p}' to existing library '{name}'")
                if not args.dry_run:
                    try:
                        jf.add_path(name, p, refresh=not args.no_refresh)
                    except SystemExit as exc:
                        warn(f"  ! could not add path '{p}': {exc}")
                        continue
                updated_paths += 1
        else:
            log(f"  = '{name}' already exists with all paths")
            unchanged += 1

    log(f"  -> {created} created, {updated_paths} path(s) added, {unchanged} unchanged"
        + (" (dry run)" if args.dry_run else ""))

    sync_scan_interval(plex, jf, args)


def sync_scan_interval(plex, jf, args):
    """Copy Plex's scheduled library scan interval (or --scan-interval) to Jellyfin."""
    if args.no_scan_interval:
        return
    if args.scan_interval:
        seconds, origin = parse_duration(args.scan_interval), "--scan-interval"
    else:
        try:
            value = int(plex.prefs().get("ScheduledLibraryUpdateInterval") or 0)
        except (SystemExit, ValueError):
            value = 0
        if value <= 0:
            log("  scan interval: Plex has none configured, leaving Jellyfin unchanged")
            return
        seconds, origin = value, "Plex"

    task = next((t for t in jf.scheduled_tasks() if t.get("Name") == "Scan Media Library"), None)
    if not task:
        warn("  ! Jellyfin has no 'Scan Media Library' task, cannot set the interval")
        return
    triggers = task.get("Triggers") or []
    current = next((t.get("IntervalTicks") for t in triggers
                    if t.get("Type") == "IntervalTrigger"), None)
    ticks = seconds * 10_000_000

    if current == ticks:
        log(f"  = scan interval already {format_duration(seconds)} ({origin})")
        return
    log(f"  + set scan interval to {format_duration(seconds)} ({origin}, was "
        f"{format_duration(current / 10_000_000) if current else 'none'})")
    if not args.dry_run:
        # keep any non-interval triggers, replace the interval one
        new_triggers = [t for t in triggers if t.get("Type") != "IntervalTrigger"]
        new_triggers.append({"Type": "IntervalTrigger", "IntervalTicks": ticks})
        jf.set_task_triggers(task["Id"], new_triggers)


# -------------------------------------------------------------- watch state

def item_target_plan(plex_item, threshold):
    """Return ('watched', None) or ('resume', offset_ms) for a Plex item."""
    if plex_item["view_count"] > 0:
        return "watched", None
    off, dur = plex_item["view_offset_ms"], plex_item["duration_ms"]
    if off > 0:
        if threshold and dur and off / dur * 100.0 >= threshold:
            return "watched", None
        return "resume", off
    return None, None


def resume_part(parts, offset_ms):
    """Pick the file part containing the resume offset: (file, offset_in_part)."""
    remaining = offset_ms
    for f, dur in parts:
        if dur and remaining >= dur:
            remaining -= dur
            continue
        return f, remaining
    return parts[0][0], offset_ms


def sync_watch_state(plex, jf, args):
    log("== Watch state")
    user = jf.find_user(args.jellyfin_user)
    if not user:
        raise SystemExit(f"Jellyfin user {args.jellyfin_user!r} not found")
    user_id = user["Id"]
    log(f"  Jellyfin user: {user['Name']}")

    by_path, by_basename = {}, {}
    for item in jf.media_items(user_id):
        p = normalize_path(item.get("Path"), args.path_maps)
        if not p:
            continue
        by_path.setdefault(p, item)
        by_basename.setdefault(os.path.basename(p), []).append(item)
    log(f"  Jellyfin media items with a path: {len(by_path)}")

    def find_item(file):
        p = normalize_path(file, args.path_maps)
        hit = by_path.get(p)
        if hit:
            return hit
        if args.match_basename:
            candidates = by_basename.get(os.path.basename(p)) or []
            if len(candidates) == 1:
                return candidates[0]
        return None

    stats = {"seen": 0, "matched": 0, "watched": 0, "resume": 0,
             "in_sync": 0, "unmatched": 0}
    unmatched_samples = []

    for sec in plex.sections():
        if sec["type"] not in PLEX_LEAF_TYPE and sec["type"] != "movie":
            continue
        for pi in plex.items(sec):
            stats["seen"] += 1
            kind, offset = item_target_plan(pi, args.watched_threshold)
            if kind is None:
                continue

            targets = []
            if kind == "watched":
                targets = [(f, None) for f, _ in pi["parts"]]
            else:
                f, off = resume_part(pi["parts"], offset)
                targets = [(f, off)]

            for file, off in targets:
                item = find_item(file)
                if not item:
                    stats["unmatched"] += 1
                    if len(unmatched_samples) < 50:
                        unmatched_samples.append(file)
                    continue
                stats["matched"] += 1
                ud = item.get("UserData") or {}
                played = bool(ud.get("Played"))
                cur_pos = int(ud.get("PlaybackPositionTicks") or 0)
                item_id = item["Id"]

                if kind == "watched":
                    want_count = max(int(ud.get("PlayCount") or 0), pi["view_count"], 1)
                    if played and int(ud.get("PlayCount") or 0) >= pi["view_count"]:
                        stats["in_sync"] += 1
                        continue
                    payload = {"Played": True, "PlayCount": want_count,
                               "PlaybackPositionTicks": 0}
                    last = iso_utc(pi["last_viewed_at"])
                    if last:
                        payload["LastPlayedDate"] = last
                    log(f"  watched: {pi['title']}  [{os.path.basename(file)}]")
                    if not args.dry_run:
                        jf.update_user_data(user_id, item_id, payload)
                    stats["watched"] += 1
                else:
                    ticks = off * TICKS_PER_MS
                    if played or abs(cur_pos - ticks) <= RESUME_TOLERANCE_TICKS:
                        stats["in_sync"] += 1
                        continue
                    log(f"  resume {off // 60000}m{(off // 1000) % 60:02d}s: {pi['title']}")
                    if not args.dry_run:
                        jf.update_user_data(user_id, item_id,
                                            {"PlaybackPositionTicks": ticks})
                    stats["resume"] += 1

    if unmatched_samples:
        warn("  unmatched files (first ones):")
        for f in unmatched_samples:
            warn(f"    {f}")
    log(f"  -> Plex items seen: {stats['seen']}, matched files: {stats['matched']}, "
        f"watched set: {stats['watched']}, resume set: {stats['resume']}, "
        f"already in sync: {stats['in_sync']}, unmatched: {stats['unmatched']}"
        + (" (dry run)" if args.dry_run else ""))


# --------------------------------------------------------------------- main

def build_parser():
    p = argparse.ArgumentParser(
        prog="plex2jellyfin",
        description="Migrate Plex libraries, watched state and resume positions to Jellyfin.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Tokens: Plex -> https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/\n"
               "        Jellyfin -> Dashboard > API Keys")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    src = p.add_argument_group("Plex")
    src.add_argument("--plex-url", default="http://localhost:32400", help="Plex server URL")
    src.add_argument("--plex-token", default=os.environ.get("PLEX_TOKEN"),
                     help="Plex token (or $PLEX_TOKEN). Migrates the account it belongs to.")
    dst = p.add_argument_group("Jellyfin")
    dst.add_argument("--jellyfin-url", default="http://localhost:8096", help="Jellyfin server URL")
    dst.add_argument("--jellyfin-api-key", default=os.environ.get("JELLYFIN_API_KEY"),
                     help="Jellyfin API key (or $JELLYFIN_API_KEY)")
    dst.add_argument("--jellyfin-user", default="admin",
                     help="Jellyfin user that receives the watch state (default: admin)")
    opt = p.add_argument_group("Options")
    opt.add_argument("--skip-libraries", action="store_true", help="do not touch Jellyfin libraries")
    opt.add_argument("--skip-watch-state", action="store_true", help="do not copy watch state")
    opt.add_argument("--scan-interval", metavar="DURATION",
                     help="library scan interval to set in Jellyfin (e.g. 30m, 2h, 1d). "
                          "Default: inherit Plex's own setting")
    opt.add_argument("--no-scan-interval", action="store_true",
                     help="do not change Jellyfin's library scan interval")
    opt.add_argument("--watched-threshold", type=float, metavar="PCT",
                     help="treat items watched at >= PCT%% progress as watched (e.g. 90)")
    opt.add_argument("--match-basename", action="store_true",
                     help="fall back to matching by file name when paths differ")
    opt.add_argument("--path-map", action="append", metavar="FROM=TO",
                     help="translate paths (e.g. --path-map /media=/data); repeatable")
    opt.add_argument("--no-refresh", action="store_true",
                     help="do not trigger a library scan after changes")
    opt.add_argument("--dry-run", action="store_true", help="print actions, change nothing")
    opt.add_argument("--insecure", action="store_true", help="do not verify TLS certificates")
    opt.add_argument("--timeout", type=int, default=60, help="HTTP timeout in seconds")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    args.path_maps = parse_path_maps(args.path_map)

    if not args.plex_token:
        raise SystemExit("missing --plex-token (or $PLEX_TOKEN)")
    if not args.jellyfin_api_key:
        raise SystemExit("missing --jellyfin-api-key (or $JELLYFIN_API_KEY)")
    if args.skip_libraries and args.skip_watch_state:
        raise SystemExit("nothing to do: both libraries and watch state are skipped")

    plex = PlexClient(args.plex_url, args.plex_token, args.timeout, args.insecure)
    jf = JellyfinClient(args.jellyfin_url, args.jellyfin_api_key, args.timeout, args.insecure)

    info = jf.system_info()
    log(f"Jellyfin {info.get('Version')} at {args.jellyfin_url} | Plex at {args.plex_url}"
        + (" | DRY RUN" if args.dry_run else ""))

    if not args.skip_libraries:
        sync_libraries(plex, jf, args)
    if not args.skip_watch_state:
        sync_watch_state(plex, jf, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
