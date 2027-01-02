"""Ship log: which Toyota carrier was at which berth, and when.

Every half hour or so this asks ShipInfo.net's free, documented preview API for
the last known position of ONE known carrier and stores it in the site's own
SQLite file. Detection then answers "which ship was at the Toyota berth when this
car left?" from that log. No browser, no login, and no outside request while a
visitor waits (except a capped lookup when somebody types in an unknown ship).

API rules (https://shipinfo.net/topos/for-agents), checked Jan 2, 2027:
  * X-Agent-Name and X-Agent-Vendor headers are required, no key
  * 6 requests a minute and 60 a day
  * positions are at least 14 hours old, which is fine for a weeks-long voyage
  * "Data by ShipInfo.net" must be shown (see the vessel card in web.py)
"""
import os, re, sqlite3, sys, threading, time
from datetime import datetime, timedelta

import requests

API = "https://shipinfo.net/topos/api/v1/bootstrap/vessels/last_position"
HEADERS = {"X-Agent-Name": "toyota-tracker",
           "X-Agent-Vendor": os.environ.get("SHIPINFO_VENDOR", "vorupe.eu")}
SCHEDULED_PER_DAY = 50      # the rest of the 60 is for lookups and retries
LOOKUPS_PER_DAY = 7
POLL_GAP = 86400 // SCHEDULED_PER_DAY
FIRST_FILL_GAP = 15         # a ship never asked about before; stays under 6 a minute
MAX_EXTRA_SHIPS = 8         # ships added by visitors
KEEP_DAYS = 150
LOG_START = "2027-01-02"    # nothing is known about sailings before this

# MMSI -> (IMO, name). The only list of ships; web.py builds TOYOTA_CARRIERS from it.
# Every number was checked against public ship registers on Jan 2, 2027, and _fetch
# refuses an answer whose name differs. Likeliest ships first: they are asked first.
CARRIERS = {
    "432716000": ("9409340", "Bishu Highway"),
    "636022937": ("9985411", "Orchid Leader"),
    "431323000": ("9308883", "Cepheus Leader"),
    "352006172": ("1024417", "Undine Highway"),
    "431816000": ("9342906", "Equuleus Leader"),
    "357795000": ("9553103", "Triton Leader"),
    "636022333": ("9925370", "Wild Rose Leader"),
    "431262000": ("9712644", "Hamburg Highway"),
    "311995000": ("9316282", "Elbe Highway"),
    "308803000": ("9316309", "Danube Highway"),
    "308654000": ("9316311", "Seine Highway"),
    "311996000": ("9316294", "Thames Highway"),
    "311001734": ("1032919", "Hibiscus Leader"),
    "432734000": ("9426374", "Pleiades Leader"),
    "311001548": ("9982718", "Hera Highway"),
    "308038000": ("9318486", "Coral Leader"),
    "308688000": ("9361811", "Emerald Leader"),
    "431912000": ("9283887", "Sagittarius Leader"),
    "309905000": ("9357327", "Garnet Leader"),
    "357682000": ("9181558", "Leo Leader"),
    "636022754": ("9174490", "Libra Leader"),
    "432817000": ("9539171", "Altair Leader"),
    "432665000": ("9442885", "Adriatic Highway"),
    "353100000": ("9675573", "Galveston Highway"),
    "373398000": ("9620683", "Morning Claire"),
    "372158000": ("9426386", "Marguerite Ace"),
    "636020245": ("9536909", "Spica Leader"),
    "248910000": ("9375288", "Toreador"),
}

# Boxes are (lat min, lat max, lon min, lon max).
# Nagoya: E5 loads only for Europe; W5 and KINJO are shared with other routes.
NAGOYA_BERTHS = [
    ("E5", True, (35.048, 35.062, 136.875, 136.892)),
    ("W5", False, (35.048, 35.062, 136.848, 136.862)),
    ("KINJO", False, (35.025, 35.040, 136.788, 136.808)),
]
HUBS = {
    "zeebrugge": (51.290, 51.330, 3.180, 3.240),
    "malmo": (55.600, 55.650, 12.980, 13.050),
    "bremerhaven": (53.540, 53.620, 8.550, 8.650),
    "southampton": (50.880, 50.920, -1.450, -1.380),
    "sagunto": (39.620, 39.660, -0.250, -0.200),
    "livorno": (43.540, 43.580, 10.280, 10.330),
    "piraeus": (37.920, 37.970, 23.600, 23.650),
    # Port-sized boxes from the map, not yet confirmed against a real Toyota call.
    "paldiski": (59.320, 59.370, 24.020, 24.120),
    "portbury": (51.470, 51.510, -2.770, -2.690),
    "gothenburg": (57.670, 57.710, 11.780, 11.930),
    "drammen": (59.720, 59.755, 10.190, 10.270),
}
NORTH = {"zeebrugge", "malmo", "bremerhaven", "southampton", "paldiski",
         "portbury", "gothenburg", "drammen"}
MED = {"sagunto", "livorno", "piraeus"}
NORTH_COUNTRIES = {"LITHUANIA", "LATVIA", "ESTONIA", "FINLAND", "SWEDEN", "NORWAY", "DENMARK",
                   "POLAND", "GERMANY", "BELGIUM", "NETHERLANDS", "UNITED KINGDOM", "IRELAND", "UK"}
MED_COUNTRIES = {"GREECE", "CYPRUS", "TURKEY", "LEBANON", "ISRAEL", "JORDAN", "EGYPT", "LIBYA",
                 "TUNISIA", "CROATIA", "SLOVENIA", "MALTA"}
# Waters where a ship may be about to berth: asked about three times as often.
BUSY_WATERS = [(30, 42, 128, 146), (48, 62, -7, 27), (34, 45, -6, 30)]
DEEP_SEA = ("nagoya", "yokkaichi", "hiroshima")
TRANSIT_DAYS = {"sagunto": 5, "livorno": 5, "piraeus": 5}

_lock = threading.Lock()    # one request to ShipInfo at a time
_blocked_until = 0.0


def _log(msg):
    print(f"[ship log] {msg}", file=sys.stderr, flush=True)


def _inside(box, lat, lon):
    return box[0] <= lat <= box[1] and box[2] <= lon <= box[3]


def _parse(ts):
    return datetime.strptime(ts[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")


def _fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def connect(path):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    # The first version asked with wrong IMO numbers, so some rows belong to other
    # ships. Start that table afresh once; the poll count stays, for the daily limit.
    cols = [r["name"] for r in db.execute("PRAGMA table_info(ship_positions)")]
    if cols and "imo" not in cols:
        db.execute("DROP TABLE ship_positions")
        db.execute("UPDATE ship_polls SET mmsi='old'")
        db.commit()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS ship_positions (
            mmsi TEXT NOT NULL, imo TEXT, observed_at TEXT NOT NULL,
            lat REAL NOT NULL, lon REAL NOT NULL, speed REAL, course REAL,
            PRIMARY KEY (mmsi, observed_at));
        CREATE TABLE IF NOT EXISTS ship_polls (
            id INTEGER PRIMARY KEY, mmsi TEXT NOT NULL, polled_at TEXT NOT NULL,
            kind TEXT NOT NULL, ok INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS ship_polls_at ON ship_polls (polled_at);
        CREATE TABLE IF NOT EXISTS ship_extra (
            mmsi TEXT PRIMARY KEY, name TEXT NOT NULL, added_at TEXT NOT NULL);
    """)
    return db


def _used(db, now, kind=None):
    since = _fmt(now - timedelta(days=1))
    if kind:
        return db.execute("SELECT COUNT(*) FROM ship_polls WHERE polled_at > ? AND kind=?",
                          (since, kind)).fetchone()[0]
    return db.execute("SELECT COUNT(*) FROM ship_polls WHERE polled_at > ?", (since,)).fetchone()[0]


def names(db):
    out = {m: n for m, (_, n) in CARRIERS.items()}
    out.update({r["mmsi"]: r["name"] for r in db.execute("SELECT mmsi, name FROM ship_extra")})
    return out


def _same_name(a, b):
    """'Bishu-Highway' and 'BISHU HIGHWAY' are the same ship."""
    return re.sub(r"[^a-z0-9]", "", str(a).lower()) == re.sub(r"[^a-z0-9]", "", str(b).lower())


def _fetch(db, mmsi, kind, now):
    """Ask ShipInfo about one ship and store the answer. Returns its vessel record or None."""
    global _blocked_until
    if time.time() < _blocked_until:
        return None
    imo, name = CARRIERS.get(mmsi, ("", ""))
    vessel, wait = None, 0
    try:
        r = requests.get(API, params={"imo": imo} if imo else {"mmsi": mmsi},
                         headers=HEADERS, timeout=20, allow_redirects=False)
        if r.status_code == 429:
            after = r.headers.get("Retry-After", "")
            wait = max(3600, min(int(after), 86400) if after.isdigit() else 0)
            raise ValueError("daily limit reached")
        if r.status_code != 200:
            raise ValueError(f"HTTP {r.status_code}")
        data = r.json().get("data") or {}
        v, p = data.get("vessel") or {}, data.get("latest_position") or {}
        if str(v.get("imo") if imo else v.get("mmsi")) != (imo or mmsi):
            raise ValueError("answer is about another ship")
        if name and not _same_name(v.get("name"), name):
            raise ValueError(f"IMO {imo} is not {name}, check CARRIERS")
        lat, lon, seen = float(p["lat"]), float(p["lng"]), _parse(p["updated"])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180) or seen > now + timedelta(hours=1):
            raise ValueError("impossible position")
        num = lambda x: float(x) if isinstance(x, (int, float)) else None
        db.execute("INSERT OR IGNORE INTO ship_positions VALUES (?,?,?,?,?,?,?)",
                   (mmsi, imo or None, _fmt(seen), lat, lon, num(p.get("speed_kn")), num(p.get("course_deg"))))
        vessel = v
    except Exception as e:
        # requests' messages can hold the whole URL; the type is enough for those
        _log(f"{mmsi}: {e if isinstance(e, ValueError) else type(e).__name__}")
    if wait:
        _blocked_until = time.time() + wait
    db.execute("INSERT INTO ship_polls (mmsi, polled_at, kind, ok) VALUES (?,?,?,?)",
               (mmsi, _fmt(now), kind, 1 if vessel else 0))
    db.commit()
    return vessel


def _next_ship(db, now):
    """The ship that is most overdue. Ships never asked about come first."""
    polled = dict(db.execute("SELECT mmsi, MAX(polled_at) FROM ship_polls GROUP BY mmsi").fetchall())
    last = {r["mmsi"]: r for r in db.execute(
        "SELECT mmsi, lat, lon, MAX(observed_at) FROM ship_positions GROUP BY mmsi")}
    best = None
    for mmsi in names(db):
        if mmsi not in polled:
            return mmsi, True
        p = last.get(mmsi)
        busy = p is not None and any(_inside(b, p["lat"], p["lon"]) for b in BUSY_WATERS)
        overdue = (now - _parse(polled[mmsi])).total_seconds() / (8 if busy else 24)
        if best is None or overdue > best[0]:
            best = (overdue, mmsi)
    return best[1], False


def poll_once(path, now=None):
    """One step of the schedule. Returns how many seconds to wait before the next."""
    now = now or datetime.utcnow()
    with _lock:
        db = connect(path)
        try:
            if time.time() < _blocked_until:
                return 600
            if _used(db, now, "scheduled") >= SCHEDULED_PER_DAY:
                return 600
            mmsi, first = _next_ship(db, now)
            if not first:
                newest = db.execute("SELECT MAX(polled_at) FROM ship_polls "
                                    "WHERE kind='scheduled'").fetchone()[0]
                if newest:          # a restart must not reset the clock
                    left = POLL_GAP - (now - _parse(newest)).total_seconds()
                    if left > 1:
                        return left
            _fetch(db, mmsi, "scheduled", now)
            db.execute("DELETE FROM ship_positions WHERE observed_at < ?",
                       (_fmt(now - timedelta(days=KEEP_DAYS)),))
            # Keep a week of polls, and always the newest one of every ship.
            db.execute("DELETE FROM ship_polls WHERE polled_at < ? AND id NOT IN "
                       "(SELECT MAX(id) FROM ship_polls GROUP BY mmsi)",
                       (_fmt(now - timedelta(days=7)),))
            db.execute("DELETE FROM ship_extra WHERE added_at < ?", (_fmt(now - timedelta(days=90)),))
            db.commit()
            return FIRST_FILL_GAP if _next_ship(db, now)[1] else POLL_GAP
        finally:
            db.close()


def start(path):
    def run():
        while True:
            try:
                wait = poll_once(path)
            except Exception as e:
                _log(f"poll failed: {type(e).__name__}: {e}")
                wait = 600
            time.sleep(max(5, wait))
    threading.Thread(target=run, name="ship-log", daemon=True).start()
    _log(f"started, {len(CARRIERS)} ships")


def position(path, mmsi, lookup=False, now=None):
    """Newest logged position of a ship, or None.

    lookup=True may ask ShipInfo about a ship that is not in the log yet, e.g. one
    a visitor typed in. Only car carriers are kept, and both the lookups per day
    and the number of added ships are capped, so nobody can use up the quota.
    """
    now = now or datetime.utcnow()
    db = connect(path)
    try:
        sql = "SELECT * FROM ship_positions WHERE mmsi=? ORDER BY observed_at DESC LIMIT 1"
        row = db.execute(sql, (mmsi,)).fetchone()
        known = names(db)
        if row is None and lookup and mmsi not in known and re.fullmatch(r"\d{9}", mmsi):
            with _lock:
                asked = db.execute("SELECT 1 FROM ship_polls WHERE mmsi=? AND polled_at > ?",
                                   (mmsi, _fmt(now - timedelta(days=1)))).fetchone()
                extra = db.execute("SELECT COUNT(*) FROM ship_extra").fetchone()[0]
                if not asked and extra < MAX_EXTRA_SHIPS and _used(db, now, "lookup") < LOOKUPS_PER_DAY:
                    v = _fetch(db, mmsi, "lookup", now)
                    if v and "vehicle" in str(v.get("type") or "").lower():
                        name = re.sub(r"[^A-Za-z0-9 .]+", " ", str(v.get("name") or "")).strip()[:60]
                        known[mmsi] = name or f"MMSI {mmsi}"
                        db.execute("INSERT OR IGNORE INTO ship_extra VALUES (?,?,?)",
                                   (mmsi, known[mmsi], _fmt(now)))
                    else:
                        db.execute("DELETE FROM ship_positions WHERE mmsi=?", (mmsi,))
                    db.commit()
            row = db.execute(sql, (mmsi,)).fetchone()
        if row is None:
            return None
        return {"mmsi": mmsi, "name": known.get(mmsi, ""), "lat": row["lat"], "lon": row["lon"],
                "speed": row["speed"] or 0, "course": row["course"], "dest": "", "eta": "",
                "updated": row["observed_at"], "source": "shipinfo",
                # every ship in the log is a listed carrier or has been checked to be one
                "car_carrier": mmsi in known}
    finally:
        db.close()


def _region(rows):
    """Which side of Europe a ship has been calling at, or None if the log can't tell."""
    hits = {"N": 0, "M": 0}
    for r in rows:
        if (r["speed"] or 0) <= 1:
            for hub, box in HUBS.items():
                if _inside(box, r["lat"], r["lon"]):
                    hits["N" if hub in NORTH else "M"] += 1
    if hits["N"] > 2 * hits["M"]:
        return "N"
    if hits["M"] > 2 * hits["N"]:
        return "M"
    return None


def _order_region(country, hub):
    country, hub = (country or "").upper(), _hub_key(hub)
    if country in NORTH_COUNTRIES or hub in NORTH:
        return "N"
    if country in MED_COUNTRIES or hub in MED:
        return "M"
    return None


def _hub_key(name):
    n = (name or "").lower().replace("ö", "o")
    return next((h for h in HUBS if h in n), "portbury" if "bristol" in n else "")


def _off_route(lat, lon):
    """Position that rules out a voyage from Japan to Europe."""
    return (-170 < lon < -30 or lon > 141 or lon <= -170 or (lat > 46 and lon > 135)
            or (lat > 32 and 117 <= lon <= 127))


def detect(path, date, leg="nagoya", dest_country="", hub_port="", window_end="", next_hub="", now=None):
    """The ship that most likely carried a car, or None.

    date: for Nagoya the day the "left the factory" email came, which is one to six
    days AFTER sailing. For a European hub, the day the car was first seen there.
    window_end: the day the car was first seen at the next hub, if known.
    final is True only when newer log entries can't change the answer.
    """
    now = now or datetime.utcnow()
    d = datetime.strptime(date, "%Y-%m-%d")
    db = connect(path)
    try:
        ships = {}
        for r in db.execute("SELECT * FROM ship_positions ORDER BY observed_at"):
            ships.setdefault(r["mmsi"], []).append(r)
        label = names(db)
    finally:
        db.close()
    found = (_from_nagoya(ships, d, dest_country, hub_port, now) if leg == "nagoya" else
             [] if leg in DEEP_SEA else _from_hub(ships, d, leg, window_end, next_hub, now))
    found = sorted((f for f in found if f["mmsi"] in label), key=lambda f: -f["score"])
    _log(f"{leg} {date}: " + (", ".join(f"{label[f['mmsi']]} ({f['score']:.0f})" for f in found[:5]) or "no ship"))
    if not found:
        return None
    win = found[0]
    near = [f for f in found[1:4] if win["score"] - f["score"] < 10]
    return {"mmsi": win["mmsi"], "name": label[win["mmsi"]], "time": win["time"],
            "berth_verified": win["final"] and not near,
            "alternates": [{"mmsi": f["mmsi"], "name": label[f["mmsi"]], "score": round(f["score"])}
                           for f in near]}


def _from_nagoya(ships, d, country, hub, now):
    start, end = d - timedelta(days=6), d          # up to the midnight before the email
    wanted, out = _order_region(country, hub), []
    for mmsi, rows in ships.items():
        best = None
        for name, europe, box in NAGOYA_BERTHS:
            hits = [r for r in rows if start <= _parse(r["observed_at"]) <= end
                    and (r["speed"] or 0) <= 1 and _inside(box, r["lat"], r["lon"])]
            if hits and (best is None or europe):
                best = (europe, hits)
        if not best:
            continue
        europe, hits = best
        box = next(b for _, _, b in NAGOYA_BERTHS if _inside(b, hits[-1]["lat"], hits[-1]["lon"]))
        if any(end < _parse(r["observed_at"]) <= end + timedelta(days=3)
               and _inside(box, r["lat"], r["lon"]) for r in rows):
            continue        # still loading after the email came, so not this car's ship
        left = _parse(hits[-1]["observed_at"])
        after = [r for r in rows if left < _parse(r["observed_at"]) <= left + timedelta(days=45)]
        if any(_off_route(r["lat"], r["lon"]) for r in after):
            continue
        region = _region(rows)
        if wanted and region and region != wanted:
            continue
        out.append({"mmsi": mmsi, "time": hits[-1]["observed_at"],
                    "score": (100 if europe else 80) + 2 * min(len(hits), 5) - (d - left).days,
                    "final": europe and now > end + timedelta(days=2)})
    return out


def _from_hub(ships, d, leg, window_end, next_hub, now):
    if leg not in HUBS:
        return []
    start, end, arrived = d - timedelta(days=2), d + timedelta(days=8), None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", window_end or ""):
        arrived = datetime.strptime(window_end, "%Y-%m-%d") + timedelta(days=1)
        if arrived > d:
            # the voyage ends at the next hub, so look back from there
            end = arrived
            start = max(start, arrived - timedelta(days=TRANSIT_DAYS.get(leg, 3) + 1))
        else:
            arrived = None
    target, out = _hub_key(next_hub), []
    for mmsi, rows in ships.items():
        hits = [r for r in rows if start <= _parse(r["observed_at"]) <= end
                and (r["speed"] or 0) <= 1 and _inside(HUBS[leg], r["lat"], r["lon"])]
        if not hits:
            continue
        left = _parse(hits[-1]["observed_at"])
        reached = bool(target and target != leg) and any(
            left < _parse(r["observed_at"]) <= (arrived or left + timedelta(days=6)) + timedelta(days=1)
            and _inside(HUBS[target], r["lat"], r["lon"]) for r in rows)
        out.append({"mmsi": mmsi, "time": hits[-1]["observed_at"],
                    "score": 50 + 2 * min(len(hits), 5) + (40 if reached else 0),
                    "final": reached and arrived is not None and now > end + timedelta(days=2)})
    return out
