"""Offline tests for the ship log. No network: ShipInfo is faked."""
import os, sys, tempfile, json
from datetime import datetime, timedelta
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TMP = tempfile.mkdtemp()
os.environ["DB_PATH"] = os.path.join(TMP, "web.db")
os.environ["ACCESS_LOG"] = os.path.join(TMP, "access.log")
import ship_log as sl

NOW = datetime(2027, 2, 20, 12)
BISHU, ORCHID, CEPHEUS, ELBE, TRITON = "432716000", "636022937", "431323000", "311995000", "357795000"
E5, W5, SEA = (35.055, 136.880), (35.055, 136.855), (4.9, 81.4)
ZEE, MALMO, PACIFIC = (51.305, 3.23), (55.62, 13.0), (40.0, 170.0)
n = [0]


def fresh():
    n[0] += 1
    sl._blocked_until = 0.0
    return os.path.join(TMP, f"{n[0]}.db")


def seed(path, mmsi, *rows):
    db = sl.connect(path)
    for when, (lat, lon), *speed in rows:
        db.execute("INSERT INTO ship_positions VALUES (?,NULL,?,?,?,?,?)",
                   (mmsi, when + ":00", lat, lon, speed[0] if speed else 0, None))
    db.commit(); db.close()


class Api:
    """Answers like the real service did on Jan 2, 2027."""
    def __init__(self, pos=SEA, status=200, kind="Vehicles Carrier\n", age=15, headers=None, other=False, name=None):
        self.calls, self.pos, self.status, self.kind, self.age = [], pos, status, kind, age
        self.headers, self.other, self.name = headers or {}, other, name
    def get(self, url, params, headers, **kw):
        assert headers["X-Agent-Name"] and headers["X-Agent-Vendor"]
        self.calls.append(params)
        api = self
        class R:
            status_code, headers = api.status, api.headers
            def json(self):
                imo = params.get("imo", "1234567")
                name = api.name or next((n.replace(" ", "-") for i, n in sl.CARRIERS.values() if i == imo), "Tannhauser-X")
                return {"status": "ok", "data": {
                    "vessel": {"name": name, "imo": 1 if api.other else int(imo),
                               "mmsi": int(params.get("mmsi", 1)), "type": api.kind},
                    "latest_position": {"lat": api.pos[0], "lng": api.pos[1], "speed_kn": 1.7, "course_deg": 306,
                                        "updated": sl._fmt(api.now - timedelta(hours=api.age))}}}
        return R()


def use(api, now=NOW):
    api.now = now
    sl.requests.get = api.get
    return api


def run(path, api, hours):
    """Runs the schedule on a fake clock; returns the time of every request."""
    now, end, times = NOW, NOW + timedelta(hours=hours), []
    while now < end:
        before = len(api.calls); api.now = now
        wait = sl.poll_once(path, now)
        if len(api.calls) > before: times.append(now)
        now += timedelta(seconds=max(5, wait))
    return times


def test_schedule_stays_inside_the_limits():
    path, api = fresh(), use(Api())
    times = run(path, api, 24 * 4)
    for i, t in enumerate(times):
        assert sum(t <= x < t + timedelta(days=1) for x in times) <= sl.SCHEDULED_PER_DAY
        assert sum(t <= x < t + timedelta(minutes=1) for x in times) <= 6
    assert len(times) > 3 * sl.SCHEDULED_PER_DAY
    assert {c["imo"] for c in api.calls[:len(sl.CARRIERS)]} == {i for i, _ in sl.CARRIERS.values()}, "every ship once first"


def test_restart_does_not_ask_again():
    path, api = fresh(), use(Api())
    run(path, api, 2)
    done = len(api.calls)
    later = NOW + timedelta(hours=2)
    api.now = later
    for _ in range(5): sl.poll_once(path, later)
    assert len(api.calls) <= done + 1


def test_ships_near_port_are_asked_more_often():
    path, api = fresh(), use(Api())
    real = api.get
    near = sl.CARRIERS[BISHU][0]
    def get(url, params, headers, **kw):
        api.pos = E5 if params["imo"] == near else SEA
        return real(url, params, headers, **kw)
    sl.requests.get = get
    run(path, api, 24 * 5)
    count = lambda i: sum(c["imo"] == i for c in api.calls)
    assert count(near) >= 2 * count(sl.CARRIERS[ORCHID][0])


def test_bad_answers_are_not_stored():
    for api in (Api(status=500), Api(status=503), Api(pos=(999, 5)), Api(other=True), Api(name="Ever Given"), Api(age=-48)):
        path = fresh(); use(api)
        sl.poll_once(path, NOW)
        db = sl.connect(path)
        assert db.execute("SELECT COUNT(*) FROM ship_positions").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM ship_polls").fetchone()[0] == 1
        db.close()


def test_ship_numbers_are_real():
    for mmsi, (imo, name) in sl.CARRIERS.items():
        assert len(mmsi) == 9 and sum(int(c) * (7 - k) for k, c in enumerate(imo[:6])) % 10 == int(imo[6]), name
    assert len({i for i, _ in sl.CARRIERS.values()}) == len(sl.CARRIERS)


def test_first_version_is_cleaned_up_once():
    path = fresh()
    db = sl.sqlite3.connect(path)
    db.executescript("""CREATE TABLE ship_positions (mmsi TEXT, observed_at TEXT, lat REAL, lon REAL, speed REAL,
                          course REAL, PRIMARY KEY (mmsi, observed_at));
                        CREATE TABLE ship_polls (id INTEGER PRIMARY KEY, mmsi TEXT NOT NULL, polled_at TEXT NOT NULL,
                          kind TEXT NOT NULL, ok INTEGER NOT NULL);""")
    db.execute("INSERT INTO ship_positions VALUES (?,?,1,2,0,0)", (CEPHEUS, sl._fmt(NOW)))
    for m in list(sl.CARRIERS)[:25]:
        db.execute("INSERT INTO ship_polls (mmsi, polled_at, kind, ok) VALUES (?,?,'scheduled',1)", (m, sl._fmt(NOW)))
    db.commit(); db.close()
    api = use(Api())
    run(path, api, 12)
    assert len(api.calls) == sl.SCHEDULED_PER_DAY - 25, "today's earlier requests still count"
    run(path, api, 48)
    assert {c["imo"] for c in api.calls} == {i for i, _ in sl.CARRIERS.values()}
    db = sl.connect(path)
    assert db.execute("SELECT COUNT(DISTINCT mmsi) FROM ship_positions").fetchone()[0] == len(sl.CARRIERS)
    db.close()


def test_limit_reply_pauses_everything():
    path, api = fresh(), use(Api(status=429, headers={"Retry-After": "7200"}))
    sl.poll_once(path, NOW); sl.poll_once(path, NOW)
    sl.position(path, "219000001", lookup=True, now=NOW)
    assert len(api.calls) == 1
    sl._blocked_until = 0.0


def test_nagoya():
    path = fresh()
    seed(path, BISHU, ("2027-01-10 03:00", E5), ("2027-01-10 11:00", E5), ("2027-01-15 00:00", SEA, 17))
    seed(path, TRITON, ("2027-01-10 05:00", E5), ("2027-01-16 00:00", PACIFIC, 17))      # went to America
    seed(path, CEPHEUS, ("2027-01-02 05:00", E5))                                         # too early
    hit = sl.detect(path, "2027-01-13", dest_country="LITHUANIA", now=NOW)
    assert hit["mmsi"] == BISHU and hit["berth_verified"] and hit["alternates"] == []
    assert sl.detect(path, "2027-02-10", now=NOW) is None


def test_ship_still_loading_after_the_email_is_not_it():
    path = fresh()
    seed(path, BISHU, ("2027-01-12 20:00", E5), ("2027-01-13 09:00", E5))
    assert sl.detect(path, "2027-01-13", now=NOW) is None


def test_two_ships_are_both_named():
    path = fresh()
    seed(path, BISHU, ("2027-01-10 03:00", E5)); seed(path, CEPHEUS, ("2027-01-11 03:00", E5))
    hit = sl.detect(path, "2027-01-13", now=NOW)
    assert hit["mmsi"] == CEPHEUS and [a["mmsi"] for a in hit["alternates"]] == [BISHU]
    assert not hit["berth_verified"], "a tie must stay open"


def test_shared_berth_and_fresh_answers_stay_open():
    path = fresh()
    seed(path, ORCHID, ("2027-01-10 03:00", W5))
    assert sl.detect(path, "2027-01-13", now=NOW)["berth_verified"] is False
    path = fresh()
    seed(path, BISHU, ("2027-01-10 03:00", E5))
    assert sl.detect(path, "2027-01-13", now=datetime(2027, 1, 13, 9))["berth_verified"] is False


def test_region():
    path = fresh()
    seed(path, BISHU, ("2026-12-01 03:00", (39.64, -0.22)), ("2027-01-10 03:00", E5))
    assert sl.detect(path, "2027-01-13", dest_country="LITHUANIA", now=NOW) is None
    assert sl.detect(path, "2027-01-13", dest_country="GREECE", now=NOW)["mmsi"] == BISHU


def test_feeder_leg():
    path = fresh()
    seed(path, ELBE, ("2027-01-20 06:00", ZEE), ("2027-01-22 08:00", MALMO))
    seed(path, TRITON, ("2027-01-20 06:00", ZEE), ("2027-01-25 08:00", SEA, 15))
    hit = sl.detect(path, "2027-01-18", "zeebrugge", "LITHUANIA", "ZEEBRUGGE", "2027-01-23", "Malmö", NOW)
    assert hit["mmsi"] == ELBE and hit["berth_verified"] and hit["alternates"] == []
    assert sl.detect(path, "2027-01-18", "vejle", now=NOW) is None


def test_lookup_is_capped():
    path, api = fresh(), use(Api())
    p = sl.position(path, "219000001", lookup=True, now=NOW)
    assert p["name"] == "Tannhauser X" and p["car_carrier"] and p["lat"] == SEA[0]
    for i in range(2, 30): sl.position(path, f"2190000{i:02d}", lookup=True, now=NOW)
    assert len(api.calls) == sl.LOOKUPS_PER_DAY
    assert sl.position(path, "219000088", now=NOW) is None and len(api.calls) == sl.LOOKUPS_PER_DAY
    path, api = fresh(), use(Api(kind="Tanker"))
    for _ in range(3): assert sl.position(path, "219000001", lookup=True, now=NOW) is None
    assert len(api.calls) == 1, "the same wrong ship is asked about once a day"


def test_web_page_flow():
    import web
    path, api = os.environ["DB_PATH"], use(Api(), datetime.utcnow())
    with web.app.app_context():
        db = web.get_db()
        for h, lf in (("a" * 16, "2027-01-13"), ("b" * 16, "2026-11-13")):
            db.execute("INSERT INTO checks (ts, order_hash, dest_country) VALUES ('2027-01-14T00:00:00', ?, 'LITHUANIA')", (h,))
            db.execute("INSERT INTO step_durations (order_hash, step, date_entered) VALUES (?, 'leftTheFactory', ?)", (h, lf))
        db.commit()
    seed(path, BISHU, ("2027-01-10 03:00", E5), ("2027-01-15 00:00", SEA, 17))
    c = web.app.test_client()
    d = c.get("/api/vessel-detect/" + "a" * 16).get_json()
    assert d["name"] == "Bishu Highway" and d["lat"] == SEA[0] and d["verified"] and d["updated"], d
    assert d["depart_date"] == "2027-01-13"
    again = c.get("/api/vessel-detect/" + "a" * 16).get_json()
    assert again["mmsi"] == BISHU and again["lat"] == SEA[0]
    assert c.get("/api/vessel-detect/" + "b" * 16).status_code == 404
    assert c.get("/api/vessel-detect/" + "c" * 16).status_code == 404
    assert c.get("/api/vessel/219000001").status_code == 404 and not api.calls, "open route must not use quota"
    r = c.post("/api/vessel-detect/" + "b" * 16, json={"mmsi": "219000001"}).get_json()
    assert r["name"] == "Tannhauser X" and r["verified"] is False, r
    assert c.get("/api/vessel-detect/" + "b" * 16).get_json()["mmsi"] == "219000001", "a typed-in ship is kept"
    use(Api(kind="Tanker"), datetime.utcnow())
    assert c.post("/api/vessel-detect/" + "a" * 16, json={"mmsi": "219000002"}).status_code == 404
    assert c.get("/api/vessel-detect/" + "a" * 16).get_json()["mmsi"] == BISHU, "a wrong ship must not replace it"
    assert c.get("/healthz").get_json() == {"status": "ok"}
    assert c.post("/internal/detect", json={}).status_code in (404, 405)
    assert "ShipInfo.net" in web.TRACKER_PAGE


if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f(); print("ok", k)
