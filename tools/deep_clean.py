#!/usr/bin/env python3
"""Deep clean: removes what Firefox won't let the Nepenthe extension delete.

Works on the profile's files directly, so it only changes anything while
Firefox is closed. It reads Nepenthe's own limit and keep list, works out which
sites are still active the way the extension does (a visit within the limit, the
keep list, or an open tab), and for every other site removes:

  - its storage folders, including third-party ones filed under it
  - its permissions, bounce-tracking record and per-site preferences
  - its HSTS, Alt-Svc and service worker records, and unused favicons

It also removes page-interaction records and thumbnails older than the limit,
and the session backups Firefox keeps from before each update.

  deep_clean.py preview            what a clean would remove (changes nothing)
  deep_clean.py clean              clean now; Firefox must be closed
  deep_clean.py restart            quit Firefox, clean, reopen it with its tabs
  deep_clean.py auto               what the background job runs (see install)
  deep_clean.py install            ask to clean once a day (macOS launchd)
  deep_clean.py uninstall

Not shipped with the extension. macOS only for restart/auto/install. Python 3.9+,
standard library only.
"""
import argparse
import fcntl
import json
import os
import plistlib
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse

EXTENSION_ID = "nepenthe-d9ac2c74@extension"
FIREFOX_BUNDLE = "org.mozilla.firefox"
LABEL = "nepenthe.deep-clean"
HOME = os.path.expanduser("~")
FIREFOX_DIR = os.path.join(HOME, "Library", "Application Support", "Firefox")
CACHE_DIR = os.path.join(HOME, "Library", "Caches", "Firefox")
STATE_DIR = os.environ.get("NEPENTHE_DEEP_CLEAN_STATE") or os.path.join(HOME, "Library", "Application Support", "nepenthe-deep-clean")
AGENT = os.path.join(HOME, "Library", "LaunchAgents", LABEL + ".plist")
UNIT_MS = {"minutes": 60e3, "hours": 3600e3, "days": 86400e3, "weeks": 7 * 86400e3}
DAY = 86400
SNOOZE = 3 * 3600  # after "Later", don't ask again for this long


# --- sites -------------------------------------------------------------------
class Domain:
    """Registrable domains from the bundled Public Suffix List. Mirrors src/domain.js."""

    def __init__(self, psl_js):
        text = read_file(psl_js)
        rules = json.loads(text[text.index('"', text.index("PSL_RULES")):text.rindex('"') + 1]).split("\n")
        self.exception = {r[1:] for r in rules if r.startswith("!")}
        self.wildcard = {r[2:] for r in rules if r.startswith("*.")}
        self.exact = {r for r in rules if r[:1] not in ("!", "*")}

    def base(self, host):
        host = (host or "").strip().lower().strip(".")
        if not host or "." not in host or ":" in host or host.startswith("[") or re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", host):
            return host
        labels = host.split(".")
        for i in range(len(labels)):
            candidate, parent = ".".join(labels[i:]), ".".join(labels[i + 1:])
            start = -1
            if candidate in self.exception:
                start = i + 1
            elif candidate in self.exact or (parent and parent in self.wildcard):
                start = i
            if start != -1:
                return host if start == 0 else ".".join(labels[start - 1:])
        return ".".join(labels[-2:])


def read_file(path, mode="r"):
    with open(path, mode, **({} if "b" in mode else {"encoding": "utf-8"})) as f:
        return f.read()


def host_of(url):
    try:
        u = urllib.parse.urlsplit(url)
        return u.hostname if u.scheme in ("http", "https", "ws", "wss", "ftp") else None
    except ValueError:
        return None


def partition_site(suffix):
    """The top-level site in an origin's ^partitionKey=(scheme,site[,port]) suffix, if any."""
    m = re.search(r"partitionKey=([^&:]+)", suffix or "")
    if not m:
        return None
    parts = urllib.parse.unquote(m.group(1)).strip("()").split(",")
    return parts[1] if len(parts) > 1 else None


# --- Firefox's file formats ---------------------------------------------------
def unsnappy(b):
    i = n = shift = 0
    while True:
        c = b[i]
        i += 1
        n |= (c & 0x7F) << shift
        shift += 7
        if c < 128:
            break
    out = bytearray()
    while i < len(b):
        tag = b[i]
        i += 1
        kind = tag & 3
        if kind == 0:
            length = tag >> 2
            if length >= 60:
                extra = length - 59
                length = int.from_bytes(b[i:i + extra], "little")
                i += extra
            length += 1
            out += b[i:i + length]
            i += length
            continue
        if kind == 1:
            length, offset = ((tag >> 2) & 7) + 4, ((tag >> 5) << 8) | b[i]
            i += 1
        else:
            width = 2 if kind == 2 else 4
            length, offset = (tag >> 2) + 1, int.from_bytes(b[i:i + width], "little")
            i += width
        for _ in range(length):
            out.append(out[-offset])
    return bytes(out)


def unmozlz4(b):
    if b[:8] != b"mozLz40\0":
        raise ValueError("not a mozlz4 file")
    b, out, i = b[12:], bytearray(), 0
    while i < len(b):
        token = b[i]
        i += 1
        length = token >> 4
        if length == 15:
            while True:
                c = b[i]
                i += 1
                length += c
                if c != 255:
                    break
        out += b[i:i + length]
        i += length
        if i >= len(b):
            break
        offset = b[i] | b[i + 1] << 8
        i += 2
        length = token & 15
        if length == 15:
            while True:
                c = b[i]
                i += 1
                length += c
                if c != 255:
                    break
        length += 4
        start = len(out) - offset
        for k in range(length):
            out.append(out[start + k])
    return bytes(out)


def read_clone(buf):
    """Just enough of Firefox's structured clone format for the extension's settings object."""
    pos = [0]

    def word():
        data, tag = struct.unpack_from("<II", buf, pos[0])
        pos[0] += 8
        return data, tag

    def string(data):
        n, latin1 = data & 0x7FFFFFFF, data >> 31
        size = n if latin1 else n * 2
        raw = buf[pos[0]:pos[0] + size]
        pos[0] += (size + 7) & ~7
        return raw.decode("latin-1" if latin1 else "utf-16-le")

    def value():
        data, tag = word()
        if tag in (0xFFFF0000, 0xFFFF0001):
            return None
        if tag == 0xFFFF0002:
            return bool(data)
        if tag == 0xFFFF0003:
            return data - (1 << 32) if data >> 31 else data
        if tag == 0xFFFF0004:
            return string(data)
        if tag in (0xFFFF0007, 0xFFFF0008):
            out = {}
            while True:
                kd, kt = word()
                if kt == 0xFFFF0013:
                    break
                key = string(kd) if kt == 0xFFFF0004 else kd  # read the key before its value
                out[key] = value()
            return [out[k] for k in sorted(k for k in out if isinstance(k, int))] if tag == 0xFFFF0007 else out
        if tag < 0xFFF00000:
            return struct.unpack("<d", struct.pack("<II", data, tag))[0]
        raise ValueError("unsupported value in the extension's storage")

    word()  # header
    return value()


def copy_db(path):
    """A private copy of a database (with its write-ahead log), safe to read while Firefox runs."""
    d = tempfile.mkdtemp(prefix="nepenthe-dc-")
    for ext in ("", "-wal"):
        if os.path.exists(path + ext):
            shutil.copy(path + ext, d)
    return os.path.join(d, os.path.basename(path)), d


def query(path, sql, args=()):
    """Rows from a copy of the database at `path`; [] if it doesn't exist or has no such table."""
    if not os.path.exists(path):
        return []
    copy, d = copy_db(path)
    try:
        con = sqlite3.connect(copy)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    finally:
        shutil.rmtree(d, ignore_errors=True)


def delete_rows(path, table, ids, column="rowid"):
    if not ids:
        return
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA secure_delete=ON")  # overwrite the deleted rows, don't just unlink them
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            con.execute(f"DELETE FROM {table} WHERE {column} IN ({','.join('?' * len(chunk))})", chunk)
        con.commit()
    finally:
        con.close()


# --- profile and settings -----------------------------------------------------
def find_profile():
    """The Firefox profile Nepenthe is installed in."""
    root = os.path.join(FIREFOX_DIR, "Profiles")
    found = []
    for name in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        try:
            if EXTENSION_ID in read_file(os.path.join(root, name, "extensions.json")):
                found.append(os.path.join(root, name))
        except OSError:
            pass
    if len(found) != 1:
        sys.exit(f"Found {len(found)} Firefox profiles with Nepenthe installed; pass --profile.")
    return found[0]


def read_settings(profile):
    """Nepenthe's saved settings, read from the extension's storage in the profile."""
    prefs = read_file(os.path.join(profile, "prefs.js"))
    m = re.search(r'user_pref\("extensions\.webextensions\.uuids", "(.*)"\);', prefs)
    uuid = json.loads(m.group(1).replace('\\"', '"')).get(EXTENSION_ID) if m else None
    if not uuid:
        raise ValueError("Nepenthe isn't installed in this profile")
    idb = os.path.join(profile, "storage", "default", f"moz-extension+++{uuid}^userContextId=4294967295", "idb")
    for name in os.listdir(idb):
        if not name.endswith(".sqlite"):
            continue
        for key, data in query(os.path.join(idb, name), "SELECT key, data FROM object_data"):
            # IndexedDB stores a string key as a type byte, then each character plus one.
            if bytes(c - 1 for c in key[1:]) == b"settings":
                return read_clone(unsnappy(data))
    raise ValueError("Nepenthe has no saved settings yet")


def is_running(profile):
    """Whether a Firefox has this profile open. Returns (running, held lock or None)."""
    try:
        f = open(os.path.join(profile, ".parentlock"), "a+")
    except OSError:
        return False, None
    try:
        fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return True, None
    return False, f  # keep it open: Firefox won't start on this profile while we hold it


def active_sites(profile, domain, cutoff_ms, keep):
    """Sites the extension would call active: visited within the limit, kept, or open in a tab."""
    visited = {domain.base(host_of(url)) for (url,) in query(
        os.path.join(profile, "places.sqlite"), "SELECT url FROM moz_places WHERE last_visit_date >= ?", (cutoff_ms * 1000,))}
    active = set(visited) | {domain.base(k) for k in keep}
    for name in ("sessionstore.jsonlz4", os.path.join("sessionstore-backups", "recovery.jsonlz4")):
        try:
            session = json.loads(unmozlz4(read_file(os.path.join(profile, name), "rb")))
        except (OSError, ValueError, IndexError):
            continue
        for window in session.get("windows", []):
            for tab in window.get("tabs", []):
                entries = tab.get("entries") or []
                if entries:
                    index = min(max(tab.get("index", len(entries)), 1), len(entries))
                    active.add(domain.base(host_of(entries[index - 1].get("url", ""))))
        break  # the first one that reads is the current session
    active.discard(None)
    active.discard("")
    return active, len(visited - {None, ""})


# --- the clean ----------------------------------------------------------------
class Clean:
    def __init__(self, profile, domain, active, cutoff_ms, apply, cache_dir=None):
        self.profile, self.domain, self.active, self.cutoff_ms, self.apply = profile, domain, active, cutoff_ms, apply
        self.cache_dir = cache_dir
        self.report = []  # (what, how many, sites)
        self.failures = []

    def p(self, *parts):
        return os.path.join(self.profile, *parts)

    def stale(self, host, suffix=""):
        """The site this record is evidence of, if that site is no longer active; else None."""
        top = partition_site(suffix)
        site = self.domain.base(top or host)
        return site if site and site not in self.active else None

    def stale_origin(self, origin):
        base, _, suffix = origin.partition("^")
        host = host_of(base)
        return self.stale(host, suffix) if host else None

    def step(self, what, fn):
        try:
            count, sites = fn()
            self.report.append((what, count, set(sites)))
        except Exception as e:  # one store failing must not stop the others
            self.failures.append(f"{what}: {e.__class__.__name__}: {e}")

    def run(self):
        self.step("site storage folders", self.storage_folders)
        self.step("permissions", self.permissions)
        self.step("bounce-tracking records", self.bounce)
        self.step("per-site preferences", self.content_prefs)
        self.step("page-interaction records older than the limit", self.page_metadata)
        self.step("unused favicons", self.favicons)
        self.step("HSTS records", lambda: self.slots("SiteSecurityServiceState.bin", 286))
        self.step("Alt-Svc records", lambda: self.slots("AlternateServices.bin", 1286))
        self.step("service worker records", self.service_workers)
        self.step("session backups from before updates", self.session_backups)
        self.step("thumbnails older than the limit", self.thumbnails)
        return self

    def storage_folders(self):
        root = self.p("storage", "default")
        doomed, sites = [], set()
        for name in os.listdir(root) if os.path.isdir(root) else []:
            if not name.startswith(("http+++", "https+++")):
                continue  # extensions' and Firefox's own storage
            origin, _, suffix = name.partition("^")
            host = origin.split("+++", 1)[1].split("+")[0]
            site = self.stale(host, suffix)
            if site:
                doomed.append(name)
                sites.add(site)
        rows = [(rowid, s) for rowid, s in ((r, self.stale_origin(o)) for r, o in query(
            self.p("storage.sqlite"), "SELECT rowid, origin FROM origin")) if s]
        if self.apply:
            for name in doomed:
                shutil.rmtree(os.path.join(root, name))
            if os.path.exists(self.p("storage.sqlite")):
                delete_rows(self.p("storage.sqlite"), "origin", [r for r, _ in rows])
                con = sqlite3.connect(self.p("storage.sqlite"))
                con.execute("UPDATE cache SET valid = 0")  # make Firefox recount what's on disk
                con.commit()
                con.close()
        return len(doomed), sites

    def permissions(self):
        path, sites, ids = self.p("permissions.sqlite"), set(), {"moz_perms": [], "moz_hosts": [], "moz_origin_interactions": []}
        for rowid, origin, kind in query(path, "SELECT id, origin, type FROM moz_perms"):
            # Types like 3rdPartyStorage^https://other.example name a second site.
            grantee = kind.split("^", 1)[1] if "^" in kind else ""
            site = self.stale_origin(origin or "") or (self.stale_origin(grantee) if grantee.startswith("http") else None)
            if site:
                ids["moz_perms"].append(rowid)
                sites.add(site)
        for rowid, host in query(path, "SELECT id, host FROM moz_hosts"):
            site = self.stale(host) if host and "." in host else None
            if site:
                ids["moz_hosts"].append(rowid)
                sites.add(site)
        for rowid, origin in query(path, "SELECT rowid, origin FROM moz_origin_interactions"):
            site = self.stale_origin(origin or "")
            if site:
                ids["moz_origin_interactions"].append(rowid)
                sites.add(site)
        if self.apply:
            for table, rows in ids.items():
                delete_rows(path, table, rows, "rowid" if table == "moz_origin_interactions" else "id")
        return sum(len(v) for v in ids.values()), sites

    def bounce(self):
        path, sites, ids = self.p("bounce-tracking-protection.sqlite"), set(), []
        for rowid, host in query(path, "SELECT rowid, siteHost FROM sites"):
            site = self.stale(host)
            if site:
                ids.append(rowid)
                sites.add(site)
        if self.apply:
            delete_rows(path, "sites", ids)
        return len(ids), sites

    def content_prefs(self):
        path, sites, groups = self.p("content-prefs.sqlite"), set(), []
        for gid, name in query(path, "SELECT id, name FROM groups"):
            host = host_of(name) if "://" in name else (name if re.fullmatch(r"[a-z0-9.-]+\.[a-z0-9-]+(:\d+)?", name) else None)
            site = self.stale(host.split(":")[0]) if host else None
            if site:
                groups.append(gid)
                sites.add(site)
        if self.apply:
            delete_rows(path, "prefs", groups, "groupID")
            delete_rows(path, "groups", groups, "id")
        return len(groups), sites

    def page_metadata(self):
        path = self.p("places.sqlite")
        ids = [r for (r,) in query(path, "SELECT id FROM moz_places_metadata WHERE created_at < ?", (self.cutoff_ms,))]
        if self.apply:
            delete_rows(path, "moz_places_metadata", ids, "id")
            if ids:  # search terms no remaining record points at
                con = sqlite3.connect(path)
                try:
                    con.execute("PRAGMA secure_delete=ON")
                    con.execute("DELETE FROM moz_places_metadata_search_queries WHERE id NOT IN "
                                "(SELECT search_query_id FROM moz_places_metadata WHERE search_query_id IS NOT NULL)")
                    con.commit()
                except sqlite3.Error:
                    pass  # older Firefox: no such table
                finally:
                    con.close()
        return len(ids), ()

    def favicons(self):
        path, sites, ids = self.p("favicons.sqlite"), set(), []
        for rowid, url in query(path, "SELECT id, icon_url FROM moz_icons WHERE id NOT IN (SELECT icon_id FROM moz_icons_to_pages)"):
            host = host_of(url)
            site = self.stale(host) if host else None
            if site:
                ids.append(rowid)
                sites.add(site)
        if self.apply:
            delete_rows(path, "moz_icons", ids, "id")
        return len(ids), sites

    def slots(self, name, size):
        """HSTS and Alt-Svc files are fixed-size slots, each with its own checksum: drop the stale ones whole."""
        path = self.p(name)
        if not os.path.exists(path):
            return 0, ()
        data = read_file(path, "rb")
        if len(data) % size:
            raise ValueError(f"{name} isn't made of {size}-byte slots; left alone")
        kept, sites, dropped = [], set(), 0
        for i in range(0, len(data), size):
            slot = data[i:i + size]
            key = slot[6:262].split(b"\0", 1)[0].decode("latin-1")
            base, _, suffix = key.partition("^")
            fields = base.split(":")
            host = fields[1] if len(fields) > 2 else fields[0]  # Alt-Svc keys are scheme:host:port:..., HSTS keys are the host
            site = self.stale(host, suffix) if "." in host else None
            if site:
                sites.add(site)
                dropped += 1
            else:
                kept.append(slot)
        if self.apply and dropped:
            with open(path, "wb") as f:
                f.write(b"".join(kept))
        return dropped, sites

    def service_workers(self):
        path = self.p("serviceworker.txt")
        if not os.path.exists(path):
            return 0, ()
        version, _, body = read_file(path).partition("\n")
        kept, sites, dropped = [], set(), 0
        for record in body.split("\n#\n"):
            lines = record.split("\n")  # origin suffix, scope, script, ...
            host = host_of(lines[1]) if len(lines) > 1 else None
            site = self.stale(host, lines[0]) if host else None
            if site:
                sites.add(site)
                dropped += 1
            else:
                kept.append(record)
        if self.apply and dropped:
            with open(path, "w", encoding="utf-8") as f:
                f.write(version + "\n" + "\n#\n".join(kept))
        return dropped, sites

    def session_backups(self):
        d = self.p("sessionstore-backups")
        names = [n for n in (os.listdir(d) if os.path.isdir(d) else []) if n.startswith("upgrade.jsonlz4-")]
        if self.apply:
            for n in names:
                os.remove(os.path.join(d, n))
        return len(names), ()

    def thumbnails(self):
        d = os.path.join(self.cache_dir, "thumbnails") if self.cache_dir else None
        old = [n for n in (os.listdir(d) if d and os.path.isdir(d) else []) if os.path.getmtime(os.path.join(d, n)) * 1000 < self.cutoff_ms]
        if self.apply:
            for n in old:
                os.remove(os.path.join(d, n))
        return len(old), ()


BACKED_UP = ["permissions.sqlite", "bounce-tracking-protection.sqlite", "content-prefs.sqlite", "places.sqlite",
             "favicons.sqlite", "storage.sqlite", "SiteSecurityServiceState.bin", "AlternateServices.bin", "serviceworker.txt"]


def backup(profile):
    """Copies of the files about to be edited, replacing the last run's. Site storage folders aren't copied."""
    dest = os.path.join(STATE_DIR, "backup")
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest, mode=0o700)
    for name in BACKED_UP:
        for ext in ("", "-wal"):
            if os.path.exists(os.path.join(profile, name + ext)):
                shutil.copy2(os.path.join(profile, name + ext), dest)


def plan(args, apply):
    profile = args.profile or find_profile()
    domain = Domain(args.psl)
    if args.amount:
        settings = {"amount": args.amount, "unit": args.unit, "keepSites": args.keep or []}
    else:
        try:
            settings = read_settings(profile)
        except (OSError, ValueError, IndexError, struct.error, sqlite3.Error) as e:
            sys.exit(f"Couldn't read Nepenthe's settings ({e}). Pass --amount, --unit and --keep instead.")
    limit_ms = max(1, int(settings.get("amount") or 7)) * UNIT_MS.get(settings.get("unit"), UNIT_MS["days"])
    cutoff_ms = int(time.time() * 1000 - limit_ms)
    keep = list(settings.get("keepSites") or []) + list(args.keep or [])
    active, visited = active_sites(profile, domain, cutoff_ms, keep)
    if not visited and not args.force:
        sys.exit("No site has a visit within the limit, so every site would count as stale. "
                 "Is history off, or the profile wrong? Pass --force to go ahead anyway.")
    cache = None if args.profile else os.path.join(CACHE_DIR, "Profiles", os.path.basename(profile))
    return profile, settings, Clean(profile, domain, active, cutoff_ms, apply, cache)


def show(clean, settings, sites=False):
    out = sys.stdout
    print(f"Limit: {settings.get('amount')} {settings.get('unit')}. Active sites: {len(clean.active)}.", file=out)
    everything = set()
    for what, count, where in clean.report:
        everything |= where
        print(f"  {count:6d}  {what}" + (f"  ({len(where)} sites)" if where else ""), file=out)
    for f in clean.failures:
        print(f"  FAILED  {f}", file=out)
    print(f"Stale sites named somewhere: {len(everything)}.", file=out)
    if sites:
        for s in sorted(everything):
            print("   ", s, file=out)


def do_clean(args, lock):
    """Cleans the profile. `lock` is the held profile lock, so Firefox can't start meanwhile."""
    profile, settings, clean = plan(args, apply=True)
    if not args.no_backup:
        backup(profile)
    clean.run()
    counts = {what: count for what, count, _ in clean.report}
    save_state(lastClean=time.time(), counts=counts, failures=len(clean.failures))  # counts only, never site names
    if lock:
        lock.close()
    return settings, clean


# --- state, popup and restart ---------------------------------------------------
def load_state():
    try:
        return json.loads(read_file(os.path.join(STATE_DIR, "state.json")))
    except (OSError, ValueError):
        return {}


def save_state(**changes):
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    state = {**load_state(), **changes}
    with open(os.path.join(STATE_DIR, "state.json"), "w") as f:
        json.dump(state, f)


def osascript(script):
    return subprocess.run(["osascript", "-e", script], capture_output=True, text=True)


def ask(hours):
    since = f"{int(hours)} hours" if hours < 1000 else "a long time"
    r = osascript(
        f'display dialog "Firefox hasn\'t had a deep clean in {since}.\n\nQuit Firefox, clean up, and reopen it? Your tabs come back." '
        'with title "Nepenthe deep clean" buttons {"Later", "Clean and restart"} default button "Clean and restart" giving up after 600')
    return "Clean and restart" in r.stdout


def tell(message):
    osascript(f'display notification "{message}" with title "Nepenthe deep clean"')


def quit_firefox(profile, wait=90):
    """Asks Firefox to quit and waits for it to let go of the profile. Returns the held lock, or None."""
    osascript(f'tell application id "{FIREFOX_BUNDLE}" to quit')
    deadline = time.time() + wait
    while time.time() < deadline:
        running, lock = is_running(profile)
        if not running:
            time.sleep(2)  # let it finish writing
            return lock
        time.sleep(1)
    return None


def restart(args):
    profile = args.profile or find_profile()
    running, lock = is_running(profile)
    if running:
        lock = quit_firefox(profile)
        if not lock:
            tell("Firefox didn't quit, so nothing was cleaned. Answer any question it is asking, then try again.")
            sys.exit("Firefox didn't quit within 90 seconds; nothing was cleaned.")
    try:
        settings, clean = do_clean(args, lock)
    finally:
        if lock:
            lock.close()  # or the Firefox we reopen finds its profile locked
        if running:
            # Firefox reads this once at startup and reopens the windows it had.
            with open(os.path.join(profile, "prefs.js"), "a", encoding="utf-8") as f:
                f.write('user_pref("browser.sessionstore.resume_session_once", true);\n')
            subprocess.run(["open", "-b", FIREFOX_BUNDLE])
    show(clean, settings)
    removed = sum(count for _, count, _ in clean.report)
    tell(f"Removed {removed} leftover records." + (f" {len(clean.failures)} steps failed." if clean.failures else ""))


def auto(args):
    """Run hourly by launchd: clean if it's been a day, asking first when Firefox is open."""
    state, now = load_state(), time.time()
    last = state.get("lastClean", 0)
    if now - last < args.every * 3600:
        return
    profile = args.profile or find_profile()
    running, lock = is_running(profile)
    if not running:
        settings, clean = do_clean(args, lock)
        return
    if now - state.get("lastAsked", 0) < SNOOZE:
        return
    save_state(lastAsked=now)
    if ask((now - last) / 3600 if last else 1e9):
        restart(args)


def install(args):
    """Copies this script beside its state and has launchd run `auto` every hour."""
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    script, psl = os.path.join(STATE_DIR, "deep_clean.py"), os.path.join(STATE_DIR, "psl-data.js")
    shutil.copy(os.path.abspath(__file__), script)
    shutil.copy(args.psl, psl)
    os.makedirs(os.path.dirname(AGENT), exist_ok=True)
    with open(AGENT, "wb") as f:
        plistlib.dump({
            "Label": LABEL,
            "ProgramArguments": ["/usr/bin/python3", script, "--psl", psl, "auto", "--every", str(args.every)],
            "StartInterval": 3600,
            "RunAtLoad": True,
            "StandardErrorPath": os.path.join(STATE_DIR, "error.log"),
        }, f)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", domain, AGENT], capture_output=True)
    r = subprocess.run(["launchctl", "bootstrap", domain, AGENT], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"launchctl couldn't load the job: {r.stderr.strip()}")
    print(f"Installed. It checks every hour and cleans once every {args.every} hours.\nScript: {script}\nJob: {AGENT}")


def uninstall(_args):
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", AGENT], capture_output=True)
    for path in (AGENT,):
        if os.path.exists(path):
            os.remove(path)
    shutil.rmtree(STATE_DIR, ignore_errors=True)
    print("Removed the job, the installed copy of the script, its state and its backup.")


def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", help="Firefox profile folder (default: the one with Nepenthe installed)")
    ap.add_argument("--psl", default=os.path.join(here, "..", "src", "psl-data.js"), help=argparse.SUPPRESS)
    ap.add_argument("--amount", type=int, help="limit, instead of Nepenthe's saved one")
    ap.add_argument("--unit", choices=sorted(UNIT_MS), default="days")
    ap.add_argument("--keep", action="append", help="a site to keep, besides Nepenthe's keep list (repeatable)")
    ap.add_argument("--force", action="store_true", help="clean even if no site looks active")
    ap.add_argument("--no-backup", action="store_true", help="don't keep copies of the edited files until the next run")
    ap.add_argument("command", choices=["preview", "clean", "restart", "auto", "install", "uninstall"], nargs="?", default="preview")
    ap.add_argument("--sites", action="store_true", help="preview: list the stale sites by name")
    ap.add_argument("--every", type=int, default=24, help="auto/install: hours between cleans")
    args = ap.parse_args(argv)

    if args.command == "preview":
        _profile, settings, clean = plan(args, apply=False)
        show(clean.run(), settings, args.sites)
    elif args.command == "clean":
        running, lock = is_running(args.profile or find_profile())
        if running:
            sys.exit("Firefox is open. Quit it first, or use `restart`.")
        show(*reversed(do_clean(args, lock)))
    elif args.command == "restart":
        restart(args)
    elif args.command == "auto":
        auto(args)
    elif args.command == "install":
        install(args)
    else:
        uninstall(args)


if __name__ == "__main__":
    main()
