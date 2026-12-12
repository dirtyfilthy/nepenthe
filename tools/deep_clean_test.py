"""Tests for deep_clean.py against a made-up Firefox profile. Run by `npm test` (test/deep-clean.test.cjs)."""
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import deep_clean as dc  # noqa: E402

NOW_MS = int(time.time() * 1000)
OLD_MS = NOW_MS - 30 * 86400 * 1000

# Nepenthe's settings record as Firefox stored it (snappy-compressed structured clone):
# enabled, 7 days, everything ticked, keep gmail.com and google.com.
SETTINGS_RECORD = bytes.fromhex(
    "D802040300010104F1FF0106700800FFFF070000800400FFFF656E61626C656400010000000200FFFF060D1840616D6F756E740000070000000300FFFF"
    "040D180C756E6974014411100C646179730110115018686973746F72791550111818636F6F6B696573151800080D501C7369746544617461118000090D"
    "181C646F776E6C6F6164055D0400001538000A0D2020636C6F7365645461620D213E40001C6B656570536974650D1F0800020001CC00FF2500080300FF"
    "156820676D61696C2E636F6D01650D680C0300FFFF116818676F6F676C652E1921380000001300FFFF000000001300FFFF")


def slot(key, size):
    return (b"\x01\x02\x00\x02\x51\x3f" + key.encode().ljust(256, b"\0")).ljust(size, b"x")


def db(path, script):
    con = sqlite3.connect(path)
    con.executescript(script)
    con.commit()
    con.close()


def rows(path, sql):
    con = sqlite3.connect(path)
    try:
        return sorted(r[0] for r in con.execute(sql))
    finally:
        con.close()


class DeepClean(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nepenthe-dc-test-")
        self.profile = p = os.path.join(self.tmp, "profile")
        os.environ["NEPENTHE_DEEP_CLEAN_STATE"] = dc.STATE_DIR = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(p, "sessionstore-backups"))
        # active.example was visited today; stale.example a month ago; kept.example is on the keep list.
        db(os.path.join(p, "places.sqlite"), f"""
            CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url TEXT, last_visit_date INTEGER);
            INSERT INTO moz_places (url, last_visit_date) VALUES ('https://www.active.example/page', {NOW_MS * 1000});
            CREATE TABLE moz_places_metadata (id INTEGER PRIMARY KEY, place_id INTEGER, created_at INTEGER);
            INSERT INTO moz_places_metadata (place_id, created_at) VALUES (1, {OLD_MS}), (1, {NOW_MS});""")
        self.folders = {
            "https+++stale.example": False,
            "https+++cdn.stale.example": False,
            "https+++tracker.example^partitionKey=%28https%2Cstale.example%29": False,
            "https+++active.example^partitionKey=%28https%2Cstale.example%29": False,  # follows the site it was under
            "https+++shell.example": False,  # an empty folder
            "http+++localhost+8080": False,
            "https+++www.active.example": True,
            "https+++tracker.example^partitionKey=%28https%2Cactive.example%29": True,
            "https+++login.kept.example^userContextId=2": True,
            "moz-extension+++1234^userContextId=4294967295": True,
            "about+home": True,
        }
        for name in self.folders:
            os.makedirs(os.path.join(p, "storage", "default", name, "ls"))
        os.rmdir(os.path.join(p, "storage", "default", "https+++shell.example", "ls"))
        db(os.path.join(p, "storage.sqlite"), """
            CREATE TABLE cache (valid INTEGER NOT NULL DEFAULT 0, build_id TEXT NOT NULL DEFAULT '');
            INSERT INTO cache VALUES (1, 'x');
            CREATE TABLE origin (repository_id INTEGER, origin TEXT);
            INSERT INTO origin VALUES (2, 'https://stale.example'), (2, 'https://www.active.example'),
              (2, 'https://tracker.example^partitionKey=%28https%2Cstale.example%29');""")
        db(os.path.join(p, "permissions.sqlite"), """
            CREATE TABLE moz_perms (id INTEGER PRIMARY KEY, origin TEXT, type TEXT);
            INSERT INTO moz_perms (origin, type) VALUES
              ('https://stale.example', 'camera'),
              ('https://www.active.example', 'camera'),
              ('https://www.active.example', '3rdPartyStorage^https://stale.example'),
              ('https://www.active.example', '3rdPartyStorage^https://kept.example'),
              ('https://embed.example^partitionKey=%28https%2Cstale.example%29', 'storageAccessAPI'),
              ('moz-extension://1234', 'persistent-storage'),
              ('about:neterror', 'x');
            CREATE TABLE moz_hosts (id INTEGER PRIMARY KEY, host TEXT);
            CREATE TABLE moz_origin_interactions (origin TEXT PRIMARY KEY, lastInteractionTime INTEGER);
            INSERT INTO moz_origin_interactions VALUES ('https://stale.example', 1), ('https://active.example', 1);""")
        db(os.path.join(p, "bounce-tracking-protection.sqlite"), """
            CREATE TABLE sites (originAttributeSuffix TEXT, siteHost TEXT, entryType INTEGER, timeStamp INTEGER);
            INSERT INTO sites VALUES ('', 'stale.example', 1, 1), ('', 'active.example', 1, 1);""")
        db(os.path.join(p, "content-prefs.sqlite"), """
            CREATE TABLE groups (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE prefs (id INTEGER PRIMARY KEY, groupID INTEGER, settingID INTEGER, value BLOB, timestamp INTEGER);
            INSERT INTO groups (name) VALUES ('stale.example'), ('www.active.example'), ('/Users/someone/file.html');
            INSERT INTO prefs (groupID, settingID) VALUES (1, 1), (2, 1), (3, 1);""")
        db(os.path.join(p, "favicons.sqlite"), """
            CREATE TABLE moz_icons (id INTEGER PRIMARY KEY, icon_url TEXT);
            CREATE TABLE moz_icons_to_pages (page_id INTEGER, icon_id INTEGER);
            INSERT INTO moz_icons (icon_url) VALUES ('https://stale.example/favicon.ico'), ('https://cdn.stale.example/used.ico'),
              ('https://active.example/favicon.ico');
            INSERT INTO moz_icons_to_pages VALUES (1, 2);""")
        with open(os.path.join(p, "SiteSecurityServiceState.bin"), "wb") as f:
            f.write(slot("stale.example", 286) + slot("www.active.example", 286)
                    + slot("api.active.example^partitionKey=%28https%2Cstale.example%29", 286))
        with open(os.path.join(p, "AlternateServices.bin"), "wb") as f:
            f.write(slot("https:stale.example:443:.:", 1286) + slot("https:www.active.example:443:.:", 1286)
                    + slot("https:cdn.example:443:.:^partitionKey=%28https%2Cactive.example%29:3", 1286))
        with open(os.path.join(p, "serviceworker.txt"), "w") as f:
            f.write("12\n\nhttps://stale.example/\nhttps://stale.example/sw.js\ntrue\n#\n"
                    "\nhttps://www.active.example/\nhttps://www.active.example/sw.js\ntrue\n#\n")
        for name in ("upgrade.jsonlz4-20260101000000", "previous.jsonlz4", "recovery.jsonlz4"):
            open(os.path.join(p, "sessionstore-backups", name), "wb").close()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_tool(self, *argv):
        out, real = io.StringIO(), sys.stdout
        sys.stdout = out
        try:
            dc.main(["--profile", self.profile, "--amount", "7", "--unit", "days", "--keep", "kept.example", *argv])
        finally:
            sys.stdout = real
        return out.getvalue()

    def snapshot(self):
        seen = {}
        for root, dirs, files in os.walk(self.profile):
            seen[os.path.relpath(root, self.profile)] = None
            for f in files:
                seen[os.path.relpath(os.path.join(root, f), self.profile)] = open(os.path.join(root, f), "rb").read()
        return seen

    def test_settings_record(self):
        self.assertEqual(dc.read_clone(dc.unsnappy(SETTINGS_RECORD)), {
            "enabled": True, "amount": 7, "unit": "days", "history": True, "cookies": True, "siteData": True,
            "downloads": True, "closedTabs": True, "keepSites": ["gmail.com", "google.com"]})

    def test_sites(self):
        d = dc.Domain(os.path.join(os.path.dirname(dc.__file__), "..", "src", "psl-data.js"))
        self.assertEqual(d.base("mail.example.co.uk"), "example.co.uk")
        self.assertEqual(d.base("alice.github.io"), "alice.github.io")
        self.assertEqual(d.base("10.0.0.1"), "10.0.0.1")
        self.assertEqual(dc.partition_site("partitionKey=%28http%2Ctop.test%2C8080%29&userContextId=2"), "top.test")

    def test_preview_changes_nothing(self):
        before = self.snapshot()
        out = self.run_tool("preview", "--sites")
        self.assertEqual(self.snapshot(), before)
        self.assertIn("     6  site storage folders", out)
        self.assertIn("stale.example", out)
        self.assertFalse(os.path.exists(dc.STATE_DIR), "a preview records nothing")

    def test_clean(self):
        p = self.profile
        self.run_tool("clean")
        left = set(os.listdir(os.path.join(p, "storage", "default")))
        self.assertEqual(left, {name for name, kept in self.folders.items() if kept})
        self.assertEqual(rows(os.path.join(p, "storage.sqlite"), "SELECT origin FROM origin"), ["https://www.active.example"])
        self.assertEqual(rows(os.path.join(p, "storage.sqlite"), "SELECT valid FROM cache"), [0])
        self.assertEqual(rows(os.path.join(p, "permissions.sqlite"), "SELECT origin || ' ' || type FROM moz_perms"), [
            "about:neterror x", "https://www.active.example 3rdPartyStorage^https://kept.example",
            "https://www.active.example camera", "moz-extension://1234 persistent-storage"])
        self.assertEqual(rows(os.path.join(p, "permissions.sqlite"), "SELECT origin FROM moz_origin_interactions"), ["https://active.example"])
        self.assertEqual(rows(os.path.join(p, "bounce-tracking-protection.sqlite"), "SELECT siteHost FROM sites"), ["active.example"])
        self.assertEqual(rows(os.path.join(p, "content-prefs.sqlite"), "SELECT name FROM groups"), ["/Users/someone/file.html", "www.active.example"])
        self.assertEqual(rows(os.path.join(p, "content-prefs.sqlite"), "SELECT groupID FROM prefs"), [2, 3])
        self.assertEqual(rows(os.path.join(p, "places.sqlite"), "SELECT created_at FROM moz_places_metadata"), [NOW_MS])
        # The stale site's icon that a page still uses stays; Firefox drops it with the page.
        self.assertEqual(rows(os.path.join(p, "favicons.sqlite"), "SELECT icon_url FROM moz_icons"),
                         ["https://active.example/favicon.ico", "https://cdn.stale.example/used.ico"])
        self.assertEqual(open(os.path.join(p, "SiteSecurityServiceState.bin"), "rb").read(), slot("www.active.example", 286))
        self.assertEqual(open(os.path.join(p, "AlternateServices.bin"), "rb").read(), slot("https:www.active.example:443:.:", 1286)
                         + slot("https:cdn.example:443:.:^partitionKey=%28https%2Cactive.example%29:3", 1286))
        self.assertEqual(open(os.path.join(p, "serviceworker.txt")).read(),
                         "12\n\nhttps://www.active.example/\nhttps://www.active.example/sw.js\ntrue\n#\n")
        self.assertEqual(sorted(os.listdir(os.path.join(p, "sessionstore-backups"))), ["previous.jsonlz4", "recovery.jsonlz4"])

        state = open(os.path.join(dc.STATE_DIR, "state.json")).read()
        self.assertNotIn("example", state, "the state file holds counts, never site names")
        self.assertEqual(json.loads(state)["counts"]["site storage folders"], 6)
        self.assertIn("permissions.sqlite", os.listdir(os.path.join(dc.STATE_DIR, "backup")))
        # A second run finds nothing left, and replaces the backup with one that no longer names the stale site.
        self.assertIn("     0  site storage folders", self.run_tool("clean"))
        for name in os.listdir(os.path.join(dc.STATE_DIR, "backup")):
            if name == "favicons.sqlite":
                continue  # still holds the stale site's icon that a page uses
            with open(os.path.join(dc.STATE_DIR, "backup", name), "rb") as f:
                self.assertFalse(b"stale.example" in f.read(), f"{name} still names the stale site after cleaning")

    def test_refuses_when_nothing_is_active(self):
        db(os.path.join(self.profile, "places.sqlite"), "DELETE FROM moz_places")
        with self.assertRaises(SystemExit):
            self.run_tool("clean")
        self.assertTrue(os.path.isdir(os.path.join(self.profile, "storage", "default", "https+++stale.example")))

    def test_refuses_while_firefox_has_the_profile(self):
        import fcntl
        import subprocess
        holder = subprocess.Popen([sys.executable, "-c", (
            "import fcntl,sys,time; f=open(sys.argv[1],'a+'); fcntl.lockf(f,fcntl.LOCK_EX); print('locked',flush=True); time.sleep(30)"),
            os.path.join(self.profile, ".parentlock")], stdout=subprocess.PIPE)
        try:
            holder.stdout.readline()
            self.assertTrue(dc.is_running(self.profile)[0])
            with self.assertRaises(SystemExit):
                self.run_tool("clean")
            self.assertTrue(os.path.isdir(os.path.join(self.profile, "storage", "default", "https+++stale.example")))
        finally:
            holder.kill()
            holder.wait()
            holder.stdout.close()
        del fcntl


if __name__ == "__main__":
    unittest.main(warnings="ignore")
