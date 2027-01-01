"""The computer's own time zone, read live, and the zone history behind old times (owner, 2026-12-31,
Z1 a and Z2 b; local_zone)."""

import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import profile_home  # noqa: F401 (a temporary SIDEDOOR_HOME, never the real one)
import local_zone
import overview_page
import user_profile
import workflow_tasks

UTC = dt.timezone.utc


def at(*parts):
    return dt.datetime(*parts, tzinfo=UTC)


class Base(unittest.TestCase):
    def setUp(self):
        home = tempfile.mkdtemp(prefix="sidedoor-zone-home-")
        self.home = Path(home)
        patcher = mock.patch.dict(os.environ, {user_profile.HOME_VARIABLE: home})
        patcher.start()
        self.addCleanup(patcher.stop)
        local_zone.reset()
        self.addCleanup(local_zone.reset)

    def pin(self, zone):
        os.environ[local_zone.VARIABLE] = zone

    def write(self, entries):
        local_zone._save(local_zone._path(), [(since, zone) for since, zone in entries])
        local_zone.reset()


class ReadTests(Base):
    def unpinned(self):
        return mock.patch.dict(os.environ, {local_zone.VARIABLE: "", "TZ": ""})

    def test_mac_reads_the_localtime_link(self):
        with self.unpinned(), mock.patch.object(local_zone.os, "readlink",
                                                return_value="/var/db/timezone/zoneinfo/America/New_York"):
            self.assertEqual(local_zone.detect(), "America/New_York")
            self.assertEqual(local_zone.name(), "America/New_York")

    def test_tz_variable_is_honoured(self):
        with self.unpinned():
            os.environ["TZ"] = ":Europe/Berlin"
            self.assertEqual(local_zone.detect(), "Europe/Berlin")

    def test_windows_maps_the_registry_name(self):
        values = {"value": "Eastern Standard Time\x00junk"}

        class Key:
            def __enter__(self):
                return self

            def __exit__(self, *unused):
                return False

        winreg = types.SimpleNamespace(HKEY_LOCAL_MACHINE=object(), OpenKey=lambda root, path: Key(),
                                       QueryValueEx=lambda key, name: (values["value"], 1))
        with self.unpinned(), mock.patch.dict(sys.modules, {"winreg": winreg}), \
                mock.patch.object(local_zone.os, "name", "nt"):
            self.assertEqual(local_zone.detect(), "America/New_York")
            values["value"] = "Tokyo Standard Time"
            self.assertEqual(local_zone.detect(), "Asia/Tokyo")
            values["value"] = "No Such Standard Time"
            self.assertEqual(local_zone.detect(), local_zone.FALLBACK)

    def test_nothing_readable_falls_back_to_pacific(self):
        with self.unpinned(), mock.patch.object(local_zone.os, "readlink", side_effect=OSError), \
                mock.patch.object(local_zone.os.path, "realpath", return_value="/etc/localtime"):
            self.assertEqual(local_zone.detect(), "America/Los_Angeles")
        with self.unpinned(), mock.patch.object(local_zone.os, "readlink", return_value="/zoneinfo/Not/AZone"):
            os.environ["TZ"] = "PST"
            self.assertEqual(local_zone.detect(), "America/Los_Angeles")

    def test_the_read_is_cached_then_read_again(self):
        with self.unpinned(), mock.patch.object(local_zone, "detect", return_value="America/New_York") as read:
            local_zone.name()
            local_zone.name()
            self.assertEqual(read.call_count, 1)
            local_zone._read["at"] -= local_zone.READ_SECONDS
            read.return_value = "America/Chicago"
            self.assertEqual(local_zone.name(), "America/Chicago")


class HistoryTests(Base):
    def entries(self):
        return json.loads((self.home / local_zone.HISTORY_FILE).read_text())

    def test_first_use_writes_then_a_change_appends(self):
        self.pin("America/New_York")
        local_zone.name()
        self.assertEqual([entry["zone"] for entry in self.entries()], ["America/New_York"])
        local_zone.name()
        self.assertEqual(len(self.entries()), 1)
        self.pin("America/Los_Angeles")
        local_zone.name()
        self.assertEqual([entry["zone"] for entry in self.entries()], ["America/New_York", "America/Los_Angeles"])

    def test_zone_at_before_between_and_after(self):
        self.write([(at(2027, 1, 1), "America/New_York"), (at(2027, 2, 1), "Asia/Tokyo")])
        self.pin("Asia/Tokyo")
        self.assertEqual(local_zone.zone_at(at(2026, 6, 1)).key, "America/Los_Angeles")
        self.assertEqual(local_zone.zone_at(at(2027, 1, 15)).key, "America/New_York")
        self.assertEqual(local_zone.zone_at(at(2027, 3, 1)).key, "Asia/Tokyo")

    def test_an_unreadable_file_never_raises(self):
        (self.home / local_zone.HISTORY_FILE).write_text("{not json")
        self.pin("America/New_York")
        self.assertEqual(local_zone.zone_at(at(2099, 1, 1)).key, "America/New_York")
        self.assertEqual([entry["zone"] for entry in self.entries()], ["America/New_York"])

    def test_two_writers_never_corrupt_the_file(self):
        script = ("import os, local_zone\n"
                  "for n in range(40):\n"
                  "    local_zone._note(['America/New_York', 'Europe/Paris'][(n + int(os.environ['WHO'])) % 2])\n")
        environment = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))
        workers = [subprocess.Popen([sys.executable, "-c", script], env=dict(environment, WHO=str(who)),
                                    cwd=str(Path(local_zone.__file__).parent)) for who in (0, 1)]
        self.assertEqual([worker.wait(60) for worker in workers], [0, 0])
        entries = self.entries()
        self.assertTrue(entries)
        self.assertTrue(all(entry["zone"] in ("America/New_York", "Europe/Paris") for entry in entries))


class FirstEntryTests(Base):
    """R1: a fresh install's zone applies to every time; an upgrade keeps older times in Pacific."""

    def test_a_fresh_install_shows_its_own_zone_for_earlier_times(self):
        self.pin("Asia/Tokyo")
        stamped = dt.datetime.now(UTC) - dt.timedelta(days=3)   # setup, before the first write
        self.assertEqual(local_zone.zone_at(stamped).key, "Asia/Tokyo")
        self.assertNotIn("JST", overview_page.when(stamped, dt.datetime.now(UTC), local_zone.DISPLAY))
        self.assertEqual(local_zone.zone_at(at(2001, 1, 1)).key, "Asia/Tokyo")

    def test_an_upgrade_keeps_older_times_in_pacific_and_its_now_in_the_new_zone(self):
        import paths
        paths.database().parent.mkdir(parents=True, exist_ok=True)
        paths.database().write_bytes(b"")   # earlier records: an upgrade
        self.pin("America/New_York")
        now = dt.datetime.now(UTC)          # the caller's own now, taken before the first call
        self.assertEqual(local_zone.zone_at(now).key, "America/New_York")
        self.assertEqual(local_zone.zone_at(now - dt.timedelta(hours=1)).key, "America/Los_Angeles")

    def test_no_home_yet_follows_the_fresh_rule_and_creates_nothing(self):
        missing = self.home / "not-yet"
        os.environ[user_profile.HOME_VARIABLE] = str(missing)
        self.pin("Asia/Tokyo")
        self.assertEqual(local_zone.zone_at(at(2001, 1, 1)).key, "Asia/Tokyo")
        self.assertFalse(missing.exists())


class WorkedExampleTests(Base):
    """The owner's Mac: updated 2026-12-31T20:00Z in New York, later a trip to Seattle."""

    def setUp(self):
        super().setUp()
        self.write([(at(2026, 12, 31, 20), "America/New_York")])
        self.pin("America/New_York")

    def test_the_service_day_follows_the_current_zone(self):
        self.assertEqual(workflow_tasks.next_day_start(at(2026, 12, 31, 21), hour=9).astimezone(UTC), at(2027, 1, 1, 14))
        local_zone._note("America/Los_Angeles", now=at(2027, 1, 10, 18))
        self.pin("America/Los_Angeles")
        self.assertEqual(workflow_tasks.next_day_start(at(2027, 1, 11), hour=9).astimezone(UTC), at(2027, 1, 11, 17))

    def test_old_times_keep_their_zone_and_say_so(self):
        when = lambda moment, now: overview_page.when(moment, now, local_zone.DISPLAY)
        self.assertEqual(when(at(2026, 12, 30, 12, 30), at(2027, 1, 7, 12)), "Dec 30, 04:30 PST")
        self.assertEqual(at(2026, 12, 30, 12, 30).astimezone(local_zone.DISPLAY).strftime("%Y-%m"), "2026-12")
        self.assertEqual(when(at(2027, 1, 1, 15), at(2027, 1, 1, 16)), "10:00")
        local_zone._note("America/Los_Angeles", now=at(2027, 1, 10, 18))
        self.pin("America/Los_Angeles")
        self.assertEqual(when(at(2027, 1, 1, 15), at(2027, 1, 11, 12)), "Jan 1, 10:00 EST")
        self.assertEqual(when(at(2027, 1, 11, 18), at(2027, 1, 11, 19)), "10:00")
        self.assertEqual(when(at(2026, 12, 30, 12, 30), at(2027, 1, 11, 12)), "Dec 30, 04:30")


class NoFixedZoneTests(unittest.TestCase):
    """2027-01-01: 1.1.2 moved the code to the computer's zone but research-prompt.md still told the AI
    the day starts at 09:00 America/Los_Angeles, so at 09:05 New York the AI refused Jan 1's plan as
    "still Dec 31". Nothing the app ships may pin a zone again: not an AI's instructions, not a
    dashboard page, not product code (local_zone.py holds the one fallback)."""

    ROOT = Path(__file__).resolve().parent.parent
    PINNED = re.compile(r"America/[A-Z][A-Za-z_]+|US/Pacific|\bPacific\b(?! Islander)|\b(?:PST|PDT)\b", re.IGNORECASE)

    def hits(self, paths):
        found = []
        for path in paths:
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if self.PINNED.search(line):
                    found.append("%s:%d: %s" % (path.relative_to(self.ROOT), number, line.strip()[:120]))
        return found

    def test_no_ai_instructions_or_dashboard_page_name_a_zone(self):
        assets = self.ROOT / "dashboard_assets"
        paths = sorted(self.ROOT.glob("*prompt*.md")) + sorted(assets.rglob("*.html")) \
            + sorted(path for path in assets.rglob("*.js") if not path.name.endswith(".min.js"))
        self.assertTrue(any(path.name == "research-prompt.md" for path in paths))   # the scan sees the file that broke
        self.assertEqual(self.hits(paths), [])

    def test_no_product_code_builds_a_fixed_zone(self):
        fixed = re.compile(r"ZoneInfo\(\s*[\"'][A-Za-z]+/")
        found = [path.name for path in sorted(self.ROOT.glob("*.py"))
                 if path.name != "local_zone.py" and not path.name.startswith("manual_")
                 and fixed.search(path.read_text(encoding="utf-8"))]
        self.assertEqual(found, [])


    def test_a_quoted_time_in_any_us_zone_reads(self):
        import outreach_history_browser as history
        for text, utc in (("September 17, 2026 at 3:45 PM EST", "2026-09-17T20:45:00+00:00"),
                          ("Jan 1, 2027 at 9:05 AM EDT", "2027-01-01T13:05:00+00:00"),
                          ("September 17, 2026 at 3:45 PM PDT", "2026-09-17T22:45:00+00:00"),
                          ("September 17, 2026 at 3:45 PM CST", "2026-09-17T21:45:00+00:00"),
                          ("September 17, 2026 at 3:45 PM AKST", "2026-09-18T00:45:00+00:00")):
            self.assertEqual(history._quoted_time(text).isoformat(), utc)
        with self.assertRaises(ValueError):
            history._quoted_time("September 17, 2026 at 3:45 PM")   # no zone: still unknown, never guessed


if __name__ == "__main__":
    unittest.main()
