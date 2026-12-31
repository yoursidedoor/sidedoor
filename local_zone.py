"""The computer's own time zone, read live (owner, 2026-12-31, Z1 a and Z2 b).

Z1 a: the service day (day_start_hour, research_hour, the budget day, nudges' business days), every
schedule and "today" follow the zone the computer is set to now. A move or a trip changes it by
itself, with no setting and no restart: `name()` reads the zone again at most every READ_SECONDS.

Z2 b: a time recorded before a change keeps showing in the zone that was in effect then. The zones
seen are kept in the Sidedoor home (HISTORY_FILE) as [{"since": UTC ISO, "zone": IANA}, ...], one
entry added whenever `name()` reads a zone other than the last one. `zone_at(moment)` is the zone in
effect at that moment; a moment before the first entry is shown in America/Los_Angeles, the zone
every version before this one showed. The first entry of a fresh install (no orchestrator database
yet) starts at EARLIEST, so its zone applies to every time; an upgrade's starts FIRST_MARGIN before
the first call (owner R1). `DISPLAY` is a tzinfo that converts each moment with `zone_at`, so `moment.astimezone(DISPLAY)`
is that moment in its own zone (its tzinfo is that ZoneInfo), and `now.astimezone(DISPLAY)` is now in
the current zone. `suffix(local, now)` is " EST" when a shown time's zone is not the current one (and
its abbreviation differs), else "": mixed times are never ambiguous, and the rest look as before.

Where the zone is read: SIDEDOOR_TIMEZONE (an IANA name; the test suite pins it, tests/profile_home.py,
and children inherit it), then TZ when it is an IANA name, then the OS (Windows: the registry's
TimeZoneKeyName mapped with CLDR's windowsZones table; macOS/Linux: the /etc/localtime link). When
nothing resolves, America/Los_Angeles (the old behaviour). Nothing here ever raises.

Several processes share the history (dashboard, applications child, orchestrator): it is written
whole to a temporary file and moved into place, so it is never half-written; two processes adding
the same change at once may lose one duplicate entry, which is harmless.
"""

import datetime as dt
import json
import os
import threading
import time
from zoneinfo import ZoneInfo

FALLBACK = "America/Los_Angeles"
VARIABLE = "SIDEDOOR_TIMEZONE"
HISTORY_FILE = "zone-history.json"
READ_SECONDS = 60
EARLIEST = dt.datetime.min.replace(tzinfo=dt.timezone.utc)   # the first entry of a fresh install (R1)
FIRST_MARGIN = dt.timedelta(minutes=5)                        # an upgrade's first entry starts this early (R1)
LOCALTIME = "/etc/localtime"
WINDOWS_KEY = r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation"

# CLDR windowsZones.xml, territory "001" (the zone each Windows time zone stands for).
WINDOWS_ZONES = {
    "Dateline Standard Time": "Etc/GMT+12",
    "UTC-11": "Etc/GMT+11",
    "Aleutian Standard Time": "America/Adak",
    "Hawaiian Standard Time": "Pacific/Honolulu",
    "Marquesas Standard Time": "Pacific/Marquesas",
    "Alaskan Standard Time": "America/Anchorage",
    "UTC-09": "Etc/GMT+9",
    "Pacific Standard Time (Mexico)": "America/Tijuana",
    "UTC-08": "Etc/GMT+8",
    "Pacific Standard Time": "America/Los_Angeles",
    "US Mountain Standard Time": "America/Phoenix",
    "Mountain Standard Time (Mexico)": "America/Mazatlan",
    "Mountain Standard Time": "America/Denver",
    "Yukon Standard Time": "America/Whitehorse",
    "Central America Standard Time": "America/Guatemala",
    "Central Standard Time": "America/Chicago",
    "Easter Island Standard Time": "Pacific/Easter",
    "Central Standard Time (Mexico)": "America/Mexico_City",
    "Canada Central Standard Time": "America/Regina",
    "SA Pacific Standard Time": "America/Bogota",
    "Eastern Standard Time (Mexico)": "America/Cancun",
    "Eastern Standard Time": "America/New_York",
    "Haiti Standard Time": "America/Port-au-Prince",
    "Cuba Standard Time": "America/Havana",
    "US Eastern Standard Time": "America/Indianapolis",
    "Turks And Caicos Standard Time": "America/Grand_Turk",
    "Paraguay Standard Time": "America/Asuncion",
    "Atlantic Standard Time": "America/Halifax",
    "Venezuela Standard Time": "America/Caracas",
    "Central Brazilian Standard Time": "America/Cuiaba",
    "SA Western Standard Time": "America/La_Paz",
    "Pacific SA Standard Time": "America/Santiago",
    "Newfoundland Standard Time": "America/St_Johns",
    "Tocantins Standard Time": "America/Araguaina",
    "E. South America Standard Time": "America/Sao_Paulo",
    "SA Eastern Standard Time": "America/Cayenne",
    "Argentina Standard Time": "America/Buenos_Aires",
    "Greenland Standard Time": "America/Godthab",
    "Montevideo Standard Time": "America/Montevideo",
    "Magallanes Standard Time": "America/Punta_Arenas",
    "Saint Pierre Standard Time": "America/Miquelon",
    "Bahia Standard Time": "America/Bahia",
    "UTC-02": "Etc/GMT+2",
    "Mid-Atlantic Standard Time": "Etc/GMT+2",
    "Azores Standard Time": "Atlantic/Azores",
    "Cape Verde Standard Time": "Atlantic/Cape_Verde",
    "UTC": "Etc/UTC",
    "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik",
    "Sao Tome Standard Time": "Africa/Sao_Tome",
    "Morocco Standard Time": "Africa/Casablanca",
    "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest",
    "Romance Standard Time": "Europe/Paris",
    "Central European Standard Time": "Europe/Warsaw",
    "W. Central Africa Standard Time": "Africa/Lagos",
    "Jordan Standard Time": "Asia/Amman",
    "GTB Standard Time": "Europe/Bucharest",
    "Middle East Standard Time": "Asia/Beirut",
    "Egypt Standard Time": "Africa/Cairo",
    "E. Europe Standard Time": "Europe/Chisinau",
    "Syria Standard Time": "Asia/Damascus",
    "West Bank Standard Time": "Asia/Hebron",
    "South Africa Standard Time": "Africa/Johannesburg",
    "FLE Standard Time": "Europe/Kiev",
    "Israel Standard Time": "Asia/Jerusalem",
    "South Sudan Standard Time": "Africa/Juba",
    "Kaliningrad Standard Time": "Europe/Kaliningrad",
    "Sudan Standard Time": "Africa/Khartoum",
    "Libya Standard Time": "Africa/Tripoli",
    "Namibia Standard Time": "Africa/Windhoek",
    "Arabic Standard Time": "Asia/Baghdad",
    "Turkey Standard Time": "Europe/Istanbul",
    "Arab Standard Time": "Asia/Riyadh",
    "Belarus Standard Time": "Europe/Minsk",
    "Russian Standard Time": "Europe/Moscow",
    "E. Africa Standard Time": "Africa/Nairobi",
    "Volgograd Standard Time": "Europe/Volgograd",
    "Iran Standard Time": "Asia/Tehran",
    "Arabian Standard Time": "Asia/Dubai",
    "Astrakhan Standard Time": "Europe/Astrakhan",
    "Azerbaijan Standard Time": "Asia/Baku",
    "Russia Time Zone 3": "Europe/Samara",
    "Mauritius Standard Time": "Indian/Mauritius",
    "Saratov Standard Time": "Europe/Saratov",
    "Georgian Standard Time": "Asia/Tbilisi",
    "Caucasus Standard Time": "Asia/Yerevan",
    "Afghanistan Standard Time": "Asia/Kabul",
    "West Asia Standard Time": "Asia/Tashkent",
    "Qyzylorda Standard Time": "Asia/Qyzylorda",
    "Ekaterinburg Standard Time": "Asia/Yekaterinburg",
    "Pakistan Standard Time": "Asia/Karachi",
    "India Standard Time": "Asia/Calcutta",
    "Sri Lanka Standard Time": "Asia/Colombo",
    "Nepal Standard Time": "Asia/Katmandu",
    "Central Asia Standard Time": "Asia/Bishkek",
    "Bangladesh Standard Time": "Asia/Dhaka",
    "Omsk Standard Time": "Asia/Omsk",
    "Myanmar Standard Time": "Asia/Rangoon",
    "SE Asia Standard Time": "Asia/Bangkok",
    "Altai Standard Time": "Asia/Barnaul",
    "W. Mongolia Standard Time": "Asia/Hovd",
    "North Asia Standard Time": "Asia/Krasnoyarsk",
    "N. Central Asia Standard Time": "Asia/Novosibirsk",
    "Tomsk Standard Time": "Asia/Tomsk",
    "China Standard Time": "Asia/Shanghai",
    "North Asia East Standard Time": "Asia/Irkutsk",
    "Singapore Standard Time": "Asia/Singapore",
    "W. Australia Standard Time": "Australia/Perth",
    "Taipei Standard Time": "Asia/Taipei",
    "Ulaanbaatar Standard Time": "Asia/Ulaanbaatar",
    "Aus Central W. Standard Time": "Australia/Eucla",
    "Transbaikal Standard Time": "Asia/Chita",
    "Tokyo Standard Time": "Asia/Tokyo",
    "North Korea Standard Time": "Asia/Pyongyang",
    "Korea Standard Time": "Asia/Seoul",
    "Yakutsk Standard Time": "Asia/Yakutsk",
    "Cen. Australia Standard Time": "Australia/Adelaide",
    "AUS Central Standard Time": "Australia/Darwin",
    "E. Australia Standard Time": "Australia/Brisbane",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "West Pacific Standard Time": "Pacific/Port_Moresby",
    "Tasmania Standard Time": "Australia/Hobart",
    "Vladivostok Standard Time": "Asia/Vladivostok",
    "Lord Howe Standard Time": "Australia/Lord_Howe",
    "Bougainville Standard Time": "Pacific/Bougainville",
    "Russia Time Zone 10": "Asia/Srednekolymsk",
    "Magadan Standard Time": "Asia/Magadan",
    "Norfolk Standard Time": "Pacific/Norfolk",
    "Sakhalin Standard Time": "Asia/Sakhalin",
    "Central Pacific Standard Time": "Pacific/Guadalcanal",
    "Russia Time Zone 11": "Asia/Kamchatka",
    "New Zealand Standard Time": "Pacific/Auckland",
    "UTC+12": "Etc/GMT-12",
    "Fiji Standard Time": "Pacific/Fiji",
    "Chatham Islands Standard Time": "Pacific/Chatham",
    "UTC+13": "Etc/GMT-13",
    "Tonga Standard Time": "Pacific/Tongatapu",
    "Samoa Standard Time": "Pacific/Apia",
    "Line Islands Standard Time": "Pacific/Kiritimati",
}

_lock = threading.Lock()
_read = {"name": None, "at": None}       # the OS zone and when (time.monotonic) it was read
_history = {"home": None, "entries": None}


def _valid(value):
    """`value` as an IANA name ZoneInfo accepts, or None."""
    value = str(value or "").strip().lstrip(":")
    if not value or value.startswith("/") or ".." in value:
        return None
    try:
        ZoneInfo(value)
    except Exception:
        return None
    return value


def _windows():
    import winreg
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, WINDOWS_KEY) as key:
        value = winreg.QueryValueEx(key, "TimeZoneKeyName")[0]
    return WINDOWS_ZONES.get(str(value).split("\x00")[0].strip())


def _posix():
    for read in (os.readlink, os.path.realpath):
        try:
            target = str(read(LOCALTIME))
        except OSError:
            continue
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1]
    return None


def detect():
    """The OS's zone as an IANA name, read now (no cache), or FALLBACK."""
    for value in (os.environ.get("TZ"),):
        if _valid(value):
            return _valid(value)
    try:
        found = _windows() if os.name == "nt" else _posix()
    except Exception:
        found = None
    return _valid(found) or FALLBACK


def name():
    """The computer's current zone (IANA), read again at most every READ_SECONDS; never raises."""
    pinned = _valid(os.environ.get(VARIABLE))
    if pinned:
        current = pinned
    else:
        with _lock:
            stamp = time.monotonic()
            if _read["name"] is None or _read["at"] is None or stamp - _read["at"] >= READ_SECONDS:
                _read["name"], _read["at"] = detect(), stamp
            current = _read["name"]
    try:
        _note(current)
    except Exception:
        pass
    return current


def zone():
    return ZoneInfo(name())


def reset():
    """Forget the cached OS read and history (tests)."""
    with _lock:
        _read["name"] = _read["at"] = None
        _history["home"] = _history["entries"] = None


# --- the history (Z2 b) -----------------------------------------------------------------------------

def _path(home=None):
    import setup_steps
    return setup_steps._home(home) / HISTORY_FILE


def _load(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entries = []
    for item in value if isinstance(value, list) else ():
        try:
            since = dt.datetime.fromisoformat(item["since"])
            entries.append((since if since.tzinfo else since.replace(tzinfo=dt.timezone.utc), _valid(item["zone"])))
        except (TypeError, KeyError, ValueError):
            continue
    entries = sorted((since, zone) for since, zone in entries if zone)
    return entries or None


def _save(path, entries):
    import setup_steps
    if not path.parent.is_dir():   # never create the home (user_profile.home picks a folder by existence)
        return False
    try:
        setup_steps._write_private(path, json.dumps(
            [{"since": since.astimezone(dt.timezone.utc).isoformat(), "zone": zone} for since, zone in entries],
            indent=1))
    except OSError:
        return False
    return True


def _note(current, now=None):
    """Make sure the history ends with `current` (first use writes it; a change appends)."""
    path = _path()
    with _lock:
        cached = _history["entries"] if _history["home"] == str(path) else None
        if cached and cached[-1][1] == current:
            return
        entries = _load(path)
        saved = True
        if not entries or entries[-1][1] != current:
            since = now or dt.datetime.now(dt.timezone.utc)
            if not entries:
                since = _first_since(since)
            entries = (entries or []) + [(since, current)]
            saved = _save(path, entries)
        # Not written (no home yet, a read-only folder): used now, and written at the next call that can.
        _history["home"], _history["entries"] = (str(path) if saved else None), entries


def _fresh():
    """True when this install has no earlier records: no orchestrator database in the home yet (every
    job, from the first round on, writes one; setup alone does not). A read that fails is not fresh."""
    try:
        import paths
        return not paths.database().exists()
    except Exception:
        return False


def _first_since(now):
    """The first entry's start (owner R1, 2026-12-31). A fresh install has no older records: its zone
    applies to every time (EARLIEST). An upgrade keeps older records in Pacific (Z2 b); the entry starts
    FIRST_MARGIN before `now`, so the `now` a caller took just before this first call is already in
    the new zone."""
    return EARLIEST if _fresh() else now - FIRST_MARGIN


def history():
    """The recorded [(since, zone name)], oldest first (at least the current zone)."""
    name()
    return list(_history["entries"] or [])


def zone_at(moment):
    """The ZoneInfo in effect at `moment` (an aware datetime; naive is read as UTC). Before the first
    entry: America/Los_Angeles, what every earlier version showed. Never raises."""
    try:
        current = name()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=dt.timezone.utc)
        found = FALLBACK
        for since, zone in _history["entries"] or [(dt.datetime.min.replace(tzinfo=dt.timezone.utc), current)]:
            if since <= moment:
                found = zone
            else:
                break
        return ZoneInfo(found)
    except Exception:
        return ZoneInfo(FALLBACK)


class _Display(dt.tzinfo):
    """Each moment in the zone in effect then (`zone_at`). `moment.astimezone(DISPLAY)` returns a
    datetime whose tzinfo is that ZoneInfo. A wall time built with tzinfo=DISPLAY (a month's first
    day) is read in the newest recorded zone whose span contains it, else the current zone."""

    def fromutc(self, moment):
        utc = moment.replace(tzinfo=dt.timezone.utc)
        return utc.astimezone(zone_at(utc))

    def _zone(self, wall):
        wall = wall.replace(tzinfo=None)
        candidates = [ZoneInfo(zone) for _, zone in reversed(history())] + [ZoneInfo(FALLBACK)]
        for candidate in candidates:
            try:
                utc = wall.replace(tzinfo=candidate).astimezone(dt.timezone.utc)
            except (OverflowError, ValueError):
                continue
            if zone_at(utc).key == candidate.key:
                return candidate
        return zone()

    def utcoffset(self, moment):
        return None if moment is None else self._zone(moment).utcoffset(moment.replace(tzinfo=None))

    def dst(self, moment):
        return None if moment is None else self._zone(moment).dst(moment.replace(tzinfo=None))

    def tzname(self, moment):
        return None if moment is None else self._zone(moment).tzname(moment.replace(tzinfo=None))

    def __repr__(self):
        return "local_zone.DISPLAY"


DISPLAY = _Display()


def localize(moment):
    """`moment` (aware; naive is UTC) in the zone in effect then."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment.astimezone(zone_at(moment))


def suffix(local, now=None):
    """" PST" when `local` (a shown time) is in a zone other than the current one and its
    abbreviation differs from the current zone's at `now`; otherwise ""."""
    try:
        current = zone()
        shown = getattr(local.tzinfo, "key", None)
        if shown is None or shown == current.key:
            return ""
        label = local.tzname()
        here = (now or dt.datetime.now(dt.timezone.utc)).astimezone(current).tzname()
        return " " + label if label and label != here else ""
    except Exception:
        return ""
