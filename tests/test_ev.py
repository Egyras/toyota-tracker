"""Offline tests for the EV stats page. No network: Toyota is faked."""
import base64, json, os, sys, tempfile, re
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")
import ev_stats


class R:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._b, self.headers = status, body, headers or {}
    def json(self):
        if self._b is None: raise ValueError
        return self._b


def jwt(claims):
    p = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"x.{p}.y"


class FakeToyota:
    """Mimics the login callbacks and the three data endpoints."""
    def __init__(self, sessions=230, public=None, contract=False, bad_pw=False, boxes=True):
        self.calls, self.n, self.public, self.contract = [], sessions, public or [], contract
        self.bad_pw, self.boxes, self.step = bad_pw, boxes, 0
        self.cookies = {}
    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        assert url.startswith(ev_stats.LOGIN_BASE), "POST outside the login host!"
        if "authenticate" in url:
            self.step += 1
            if self.step == 1:
                return R(200, {"callbacks": [{"type": "NameCallback",
                    "output": [{"value": "User Name"}], "input": [{"value": ""}]}]})
            if self.step == 2:
                assert kw["json"]["callbacks"][0]["input"][0]["value"] == "me@x.lt"
                return R(200, {"callbacks": [{"type": "PasswordCallback",
                    "output": [{"value": "Password"}], "input": [{"value": ""}]}]})
            if self.bad_pw: return R(401, {})
            assert kw["json"]["callbacks"][0]["input"][0]["value"] == "pw"
            return R(200, {"tokenId": "TID*1"})
        assert kw["headers"]["authorization"] == ev_stats.APP_BASIC_AUTH
        assert kw["data"]["code"] == "CODE9"
        return R(200, {"access_token": "AT", "id_token": jwt({"uuid": "guid-1"}),
                       "refresh_token": "RT", "expires_in": 3600})
    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        if "authorize" in url:
            assert kw["headers"]["cookie"] == "iPlanetDirectoryPro=TID*1"
            assert kw["allow_redirects"] is False
            return R(302, None, {"location": "com.toyota.oneapp:/oauth2Callback?code=CODE9&iss=x"})
        h = kw["headers"]
        assert h["authorization"] == "Bearer AT" and h["x-guid"] == "guid-1"
        assert h["X-device-timezone"] == "Europe/Vilnius"
        path = url[len(ev_stats.API_BASE):]
        if path == "/v2/vehicle/guid":
            return R(200, {"payload": [{"vin": "VIN123"}]})
        assert h["vin"] == "VIN123"
        if path == "/v1/home-charging/charge-boxes":
            return R(200, {"payload": [{"serialNumber": "TACW-1"}]}) if self.boxes else R(404, {})
        if path.endswith("/charging-sessions-history"):
            page = kw["params"]["page"]; assert kw["params"]["pageSize"] == 100
            rows = []
            for i in range(page * 100, min(self.n, page * 100 + 100)):
                d = 1 + i % 28; m = 11 - (i // 28) % 3
                rows.append({"transactionId": i, "startTime": f"2026-{m:02d}-{d:02d}T22:30:00Z",
                             "stopTime": f"2026-{m:02d}-{d:02d}T23:50:00.123456789Z" if i % 9 else None,
                             "consumption": 0 if i % 4 == 0 else 10 + i % 40 + 0.46,
                             "duration": {"hour": 5, "minute": 11},
                             "chargingMode": "SMART_CHARGING", "isGuestSession": i % 50 == 1})
            return R(200, {"payload": {"data": rows, "metadata": {"pagination": {"totalCount": self.n}}}})
        if path == "/v1/poi-service/pois/contract/state":
            return R(200, {"payload": {"active": self.contract}})
        if path == "/v1/poi-service/public-charging/history":
            assert kw["params"] == {"months": 12}
            return R(200, {"payload": {"chargingHistorySessions": self.public}})
        return R(403, {})


def test_login_and_fetch():
    f = FakeToyota()
    ev_stats.requests.Session = lambda: f
    f.cookies = type("C", (), {"clear": lambda s: None})()
    d = ev_stats.load("me@x.lt", "pw", "Europe/Vilnius")
    api = [c for c in f.calls if c[1].startswith(ev_stats.API_BASE)]
    assert api and all(c[0] == "GET" for c in api), "non-GET sent to the vehicle API"
    assert not any("realtime-status" in c[1] or "remote" in c[1] for c in f.calls)
    pages = [c for c in api if c[1].endswith("history") and "home-charging" in c[1]]
    assert len(pages) == 3, len(pages)                      # 230 rows -> 3 pages
    expect = sum(1 for i in range(230) if i % 9 and i % 4)
    assert len(d["home"]["sessions"]) == expect
    assert d["home"]["empty"] == sum(1 for i in range(230) if i % 9 and i % 4 == 0)
    assert d["home"]["sessions"][0]["minutes"] == 311
    assert d["public"] == {"contract": False, "sessions": []}
    return d


def test_bad_password():
    f = FakeToyota(bad_pw=True); f.cookies = type("C", (), {"clear": lambda s: None})()
    ev_stats.requests.Session = lambda: f
    try: ev_stats.load("me@x.lt", "nope", "Europe/Vilnius"); assert False
    except ev_stats.EvLoginError: pass


def test_no_wallbox_and_public():
    pub = [{"start": "2026-10-03T12:00:00+02:00", "end": "2026-10-03T12:40:00+02:00",
            "kWh": 31.5, "grossAmount": 18.9, "currency": "EUR", "location": "<b>Ionity</b>",
            "city": "Kaunas", "address": "A1 100 km"}]
    f = FakeToyota(boxes=False, public=pub, contract=True)
    f.cookies = type("C", (), {"clear": lambda s: None})()
    ev_stats.requests.Session = lambda: f
    d = ev_stats.load("me@x.lt", "pw", "Europe/Vilnius")
    assert d["home_error"] and d["home"] is None
    assert d["public"]["sessions"][0]["minutes"] == 40
    return d


def test_tz():
    assert ev_stats.clean_timezone("Europe/Vilnius") == "Europe/Vilnius"
    assert ev_stats.clean_timezone("x\r\nEvil: 1") == "Europe/Brussels"
    assert ev_stats.clean_timezone("America/Argentina/Buenos_Aires").startswith("America")


def test_pages():
    import web
    c = web.app.test_client()
    orig = open(os.path.join(os.path.dirname(web.__file__), "web.py.orig")).read() \
        if os.path.exists("web.py.orig") else None
    r = c.get("/"); assert r.status_code == 200 and b"Check my order" in r.data
    assert b'href="/ev"' in r.data and b"Your EV stats" in r.data
    assert c.get("/stats").status_code == 200
    assert c.get("/healthz").json["status"] == "ok"
    r = c.get("/ev"); html = r.data.decode()
    assert r.status_code == 200 and "Show my charging history" in html
    assert r.headers["Cache-Control"] == "no-store" and "Content-Security-Policy" in r.headers
    assert 'nav-link active' in html.split('href="/ev"')[1][:40]
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

    # no CSRF token -> refused, Toyota never contacted
    called = []; real_load = ev_stats.load
    ev_stats.load = lambda *a: called.append(a) or (_ for _ in ()).throw(AssertionError)
    r = c.post("/ev", data={"username": "a@b.c", "password": "p"})
    assert b"untrusted page" in r.data and not called
    assert b"form.submit()" not in r.data            # no auto-retry after an error

    ev_stats.load = real_load
    data = test_login_and_fetch()
    ev_stats.load = lambda u, p, tz: data
    r = c.post("/ev", data={"username": "me@x.lt", "password": "pw", "tz": "Europe/Vilnius",
                            "csrf_token": token})
    html = r.data.decode()
    assert r.status_code == 200 and "Home charging sessions" in html and "5 h 11 min" in html
    assert "00:30" in html and "Europe/Vilnius" in html      # 22:30Z shown as 00:30 local
    assert "No public charging contract" in html and "pw" not in re.sub(r"<script.*?</script>", "", html, flags=re.S).split("container")[1]
    open("/tmp/ev_home.html", "w").write(html)

    ev_stats.load = real_load
    data2 = test_no_wallbox_and_public()
    ev_stats.load = lambda u, p, tz: data2
    html = c.post("/ev", data={"username": "me@x.lt", "password": "pw", "tz": "bogus tz!",
                               "csrf_token": token}).data.decode()
    assert "&lt;b&gt;Ionity&lt;/b&gt;, Kaunas" in html and "18.90 EUR" in html
    assert "No Toyota wallbox history could be read" in html and "Europe/Brussels" in html
    open("/tmp/ev_public.html", "w").write(html)

    def boom(*a): raise ev_stats.EvLoginError("x")
    ev_stats.load = boom
    r = c.post("/ev", data={"username": "a@b.c", "password": "p", "csrf_token": token})
    assert b"did not accept" in r.data
    def boom2(*a): raise RuntimeError("secret https://x/?p=1")
    ev_stats.load = boom2
    r = c.post("/ev", data={"username": "a@b.c", "password": "p", "csrf_token": token})
    assert b"Could not load your charging history" in r.data and b"secret" not in r.data

    # rate limit: 10 per 5 minutes (5 used above)
    for _ in range(5): c.post("/ev", data={"username": "a@b.c", "password": "p", "csrf_token": token})
    r = c.post("/ev", data={"username": "a@b.c", "password": "p", "csrf_token": token})
    assert b"Too many attempts" in r.data
    # tracker login has its own counter and still answers
    r = c.post("/", data={"username": "", "password": "", "csrf_token": token})
    assert r.status_code == 200 and b"Too many login" not in r.data

    web.ROLE = "scraper"
    assert c.get("/ev").status_code == 404
    web.ROLE = "web"


if __name__ == "__main__":
    for n, fn in list(globals().items()):
        if n.startswith("test_"): fn(); print("ok", n)
