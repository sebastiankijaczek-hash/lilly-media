#!/usr/bin/env python3
"""Lilly Bluesky poster.

Reads bsky/schedule.json from the public lilly-media repo, and publishes every
entry whose time has come and which has not been posted yet.

Run every few minutes from cron. Needs only the Python standard library.

Config: /root/lilly-bsky/config.json
  {"handle": "itslillysummer.bsky.social", "app_password": "xxxx-xxxx-xxxx-xxxx"}

Usage:
  python3 bsky_poster.py            # post everything that is due
  python3 bsky_poster.py --dry-run  # log in, show what is due, post nothing
  python3 bsky_poster.py --list     # show the whole schedule and its status
  python3 bsky_poster.py --check    # test the login only, post nothing
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(BASE, "config.json")
STATE = os.path.join(BASE, "posted.json")
REPO_RAW = "https://raw.githubusercontent.com/sebastiankijaczek-hash/lilly-media/main/"
SCHEDULE_URL = REPO_RAW + "bsky/schedule.json"
PDS = "https://bsky.social/xrpc/"
TZ = ZoneInfo("Europe/Berlin")
MAX_BLOB = 976_000  # Bluesky image limit is ~1 MB
MAX_LATE_HOURS = 12  # never post an entry that is more than this late


def log(msg):
    print(f"{datetime.now(TZ):%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def http(url, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def xrpc(name, body=None, token=None, raw=None, content_type="application/json"):
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if raw is not None:
        data = raw
        headers["Content-Type"] = content_type
    else:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    try:
        return json.loads(http(PDS + name, data=data, headers=headers, method="POST"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{name} failed: {e.code} {e.read().decode(errors='ignore')}")


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_state(state):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE)


def facets_for(text):
    """Make #hashtags and links clickable (Bluesky needs byte offsets)."""
    out = []
    b = text.encode()
    for m in re.finditer(rb"(?:^|\s)(#[^\d\s#][^\s#]*)", b):
        tag = m.group(1)
        start = m.start(1)
        out.append({
            "index": {"byteStart": start, "byteEnd": start + len(tag)},
            "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": tag[1:].decode()}],
        })
    for m in re.finditer(rb"https?://[^\s]+", b):
        out.append({
            "index": {"byteStart": m.start(), "byteEnd": m.end()},
            "features": [{"$type": "app.bsky.richtext.facet#link", "uri": m.group().decode()}],
        })
    return out


def jpeg_size(data):
    """Width/height from a JPEG header, for the aspect ratio. None if unknown."""
    i = 2
    while i < len(data) - 9:
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        length = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2):
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return w, h
        i += 2 + length
    return None


def entry_time(e):
    return datetime.fromisoformat(f"{e['date']}T{e.get('time', '18:00')}").replace(tzinfo=TZ)


def entry_id(e):
    return e.get("id") or f"{e['date']}_{e.get('time', '18:00')}"


def main():
    dry = "--dry-run" in sys.argv
    listing = "--list" in sys.argv
    state = load_json(STATE, {})
    schedule = json.loads(http(SCHEDULE_URL + f"?t={int(datetime.now().timestamp())}"))
    now = datetime.now(TZ)

    if listing:
        for e in sorted(schedule, key=entry_time):
            eid = entry_id(e)
            status = "POSTED " + state[eid]["at"] if eid in state else ("DUE" if entry_time(e) <= now else "waiting")
            print(f"{entry_time(e):%d.%m %H:%M}  {status:<22} {e['text'][:60]!r}")
        return

    due = [e for e in schedule if entry_id(e) not in state and entry_time(e) <= now]
    if "--check" in sys.argv:
        due = due or [None]  # force a login test
    if not due:
        return
    cfg = load_json(CONFIG, None)
    if not cfg:
        log(f"missing {CONFIG}")
        sys.exit(1)
    session = xrpc("com.atproto.server.createSession",
                   {"identifier": cfg["handle"], "password": cfg["app_password"]})
    token, did = session["accessJwt"], session["did"]
    log(f"logged in as {session['handle']}")
    due = [e for e in due if e is not None]
    if "--check" in sys.argv:
        log(f"check OK, {len(due)} post(s) due now")
        return

    for e in sorted(due, key=entry_time):
        eid = entry_id(e)
        late = (now - entry_time(e)).total_seconds() / 3600
        if late > MAX_LATE_HOURS:
            log(f"SKIP {eid}: {late:.0f} h late")
            state[eid] = {"at": now.isoformat(), "skipped": True}
            save_state(state)
            continue
        if len(e["text"]) > 300:
            log(f"SKIP {eid}: text longer than 300 characters")
            continue
        if dry:
            log(f"DRY-RUN would post {eid}: {e['text'][:60]!r} with {e.get('images', [])}")
            continue

        images = []
        for path in e.get("images", []):
            data = http(REPO_RAW + path)
            if len(data) > MAX_BLOB:
                raise RuntimeError(f"{path} is {len(data)} bytes, Bluesky allows ~1 MB")
            blob = xrpc("com.atproto.repo.uploadBlob", token=token, raw=data, content_type="image/jpeg")["blob"]
            img = {"alt": e.get("alt", ""), "image": blob}
            size = jpeg_size(data)
            if size:
                img["aspectRatio"] = {"width": size[0], "height": size[1]}
            images.append(img)

        record = {
            "$type": "app.bsky.feed.post",
            "text": e["text"],
            "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "langs": ["en"],
        }
        f = facets_for(e["text"])
        if f:
            record["facets"] = f
        if images:
            record["embed"] = {"$type": "app.bsky.embed.images", "images": images}
        if e.get("labels"):
            # allowed: "sexual" (suggestive), "nudity", "porn", "graphic-media"
            record["labels"] = {"$type": "com.atproto.label.defs#selfLabels",
                                "values": [{"val": v} for v in e["labels"]]}

        res = xrpc("com.atproto.repo.createRecord",
                   {"repo": did, "collection": "app.bsky.feed.post", "record": record}, token=token)
        state[eid] = {"at": now.isoformat(), "uri": res["uri"]}
        save_state(state)
        log(f"POSTED {eid}: {res['uri']}")


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:  # keep cron logs readable
        log(f"ERROR {ex}")
        sys.exit(1)
