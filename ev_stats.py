"""Read-only charging history from Toyota Connected Services Europe.

Used by the "Your EV stats" page of the tracker. Kept in its own module so the
order tracker in web.py does not depend on it: if anything here fails, that page
shows an error and nothing else is affected.

What it does
  * signs in with the user's My Toyota e-mail and password the same way the
    MyToyota phone app does (b2c-login.toyota-europe.com),
  * reads the home wallbox charging history and the public charging history.

What it never does
  * no request other than GET is sent to the vehicle API, so nothing on the car,
    the wallbox or the account can be changed,
  * the car is never woken up (no realtime-status call),
  * nothing is stored: no database, no file, no log line with personal data.

Only `requests` and the standard library are needed.
"""

import base64
import hashlib
import hmac
import json
import re
import uuid as _uuid
from datetime import datetime, timezone

import requests

API_BASE = "https://ctpa-oneapi.tceu-ctp-prd.toyotaconnectedeurope.io"
LOGIN_BASE = "https://b2c-login.toyota-europe.com"
AUTHENTICATE_URL = (LOGIN_BASE + "/json/realms/root/realms/tme/authenticate"
                    "?authIndexType=service&authIndexValue=oneapp")
AUTHORIZE_URL = (LOGIN_BASE + "/oauth2/realms/root/realms/tme/authorize"
                 "?client_id=oneapp&scope=openid+profile+write&response_type=code"
                 "&redirect_uri=com.toyota.oneapp:/oauth2Callback"
                 "&code_challenge=plain&code_challenge_method=plain")
TOKEN_URL = LOGIN_BASE + "/oauth2/realms/root/realms/tme/access_token"

# Public constants of the MyToyota app (the same ones the open-source pytoyoda
# client uses). They identify the app, not a user.
# Toyota's gateway refuses old app versions with 403 (2.14.0 stopped working on
# 2026-12-16; 2.26.1 is the lowest accepted). If every data call starts failing
# while the login still works, check this first.
CLIENT_VERSION = "2.26.1"
APP_API_KEY = "tTZipv6liF74PwMfk9Ed68AQ0bISswwf3iHQdqcF"
APP_BASIC_AUTH = "basic b25lYXBwOm9uZWFwcA=="

TIMEOUT = 20
MAX_PAGES = 20            # 100 sessions per page
PUBLIC_MONTHS = 12

_TZ_RE = re.compile(r"^[A-Za-z_]+(?:/[A-Za-z0-9_+\-]+){0,2}$")
_SERIAL_RE = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")


class EvLoginError(Exception):
    """E-mail or password rejected, or the account needs a second factor."""


class EvApiError(Exception):
    """Toyota answered with something unexpected."""


def clean_timezone(value, default="Europe/Brussels"):
    """The wallbox API needs the caller's time zone; accept only a plain IANA name."""
    value = (value or "").strip()
    return value if len(value) <= 64 and _TZ_RE.match(value) else default


def _jwt_claims(token):
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part.encode()))
    except Exception:
        raise EvApiError("unreadable id token")


def login(username, password, http=None):
    """Return (access_token, account_uuid). Raises EvLoginError / EvApiError."""
    http = http or requests.Session()
    data = {}
    token_id = None
    for _ in range(10):
        for cb in data.get("callbacks") or []:
            kind = cb.get("type")
            prompt = ((cb.get("output") or [{}])[0] or {}).get("value")
            if kind == "NameCallback" and prompt == "User Name":
                cb["input"][0]["value"] = username
            elif kind == "PasswordCallback":
                cb["input"][0]["value"] = password
            elif kind == "TextOutputCallback" and prompt == "User Not Found":
                raise EvLoginError("user not found")
        resp = http.post(AUTHENTICATE_URL, json=data, timeout=TIMEOUT)
        if resp.status_code in (400, 401, 403):
            raise EvLoginError("credentials rejected")
        if resp.status_code != 200:
            raise EvApiError(f"authenticate returned {resp.status_code}")
        data = resp.json()
        if "tokenId" in data:
            token_id = data["tokenId"]
            break
    if not token_id:
        # Ten rounds without a token: wrong password, or a step this flow cannot
        # answer (two-factor code, forced password change, consent screen).
        raise EvLoginError("sign-in not completed")

    http.cookies.clear()      # send exactly one cookie below, not the jar's as well
    resp = http.get(AUTHORIZE_URL, headers={"cookie": f"iPlanetDirectoryPro={token_id}"},
                    allow_redirects=False, timeout=TIMEOUT)
    location = resp.headers.get("location", "")
    match = re.search(r"[?&]code=([^&]+)", location)
    if resp.status_code != 302 or not match:
        raise EvApiError(f"authorize returned {resp.status_code}")

    resp = http.post(TOKEN_URL, headers={"authorization": APP_BASIC_AUTH},
                     data={"client_id": "oneapp", "code": match.group(1),
                           "redirect_uri": "com.toyota.oneapp:/oauth2Callback",
                           "grant_type": "authorization_code",
                           "code_verifier": "plain"},
                     timeout=TIMEOUT)
    if resp.status_code != 200:
        raise EvApiError(f"token returned {resp.status_code}")
    tokens = resp.json()
    if "access_token" not in tokens or "id_token" not in tokens:
        raise EvApiError("token response incomplete")
    account = _jwt_claims(tokens["id_token"]).get("uuid")
    if not account:
        raise EvApiError("no account id in token")
    return tokens["access_token"], account


class ToyotaReadOnly:
    """GET-only client for the vehicle API. There is deliberately no other verb."""

    def __init__(self, access_token, account_uuid, tz, http=None):
        self._http = http or requests.Session()
        self._token = access_token
        self._uuid = account_uuid
        self._tz = tz

    def _headers(self, vin=None):
        client_ref = hmac.new(CLIENT_VERSION.encode(), self._uuid.encode(),
                              hashlib.sha256).hexdigest()
        h = {
            "x-api-key": APP_API_KEY, "API_KEY": APP_API_KEY,
            "x-guid": self._uuid, "guid": self._uuid,
            "x-client-ref": client_ref,
            "x-correlationid": str(_uuid.uuid4()),
            "x-appversion": CLIENT_VERSION, "x-channel": "ONEAPP",
            "x-brand": "T", "x-region": "EU", "x-user-region": "EU",
            "authorization": f"Bearer {self._token}",
            "user-agent": "okhttp/4.10.0",
            "X-device-timezone": self._tz, "X-locale": "en-GB",
            "X-app-language": "en", "X-osname": "Android", "X-osversion": "15",
        }
        if vin:
            h["vin"] = vin
        return h

    def get(self, path, vin=None, params=None):
        resp = self._http.get(API_BASE + path, headers=self._headers(vin),
                              params=params, timeout=TIMEOUT)
        if resp.status_code != 200:
            raise EvApiError(f"GET {path.split('?')[0]} returned {resp.status_code}")
        try:
            return resp.json()
        except ValueError:
            raise EvApiError("response was not JSON")


def _parse_ts(value):
    if not value:
        return None
    try:
        text = re.sub(r"(\.\d{6})\d+", r"\1", str(value).strip()).replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _minutes(value, start=None, stop=None):
    """Duration in minutes from {hour, minute}, a number of seconds, or the times."""
    if isinstance(value, dict):
        return int(_num(value.get("hour")) * 60 + _num(value.get("minute")))
    if isinstance(value, (int, float)) and value > 0:
        return int(value // 60)
    if start and stop and stop > start:
        return int((stop - start).total_seconds() // 60)
    return None


def parse_home_sessions(payload, serial=""):
    """Finished wallbox sessions that delivered energy, newest first.

    Toyota also lists plug-in events with zero energy; those are not charges and
    are counted separately rather than shown.
    """
    sessions, empty = [], 0
    for s in (payload or {}).get("data") or []:
        start, stop = _parse_ts(s.get("startTime")), _parse_ts(s.get("stopTime"))
        if not start or not stop:
            continue                                   # still charging
        kwh = _num(s.get("consumption"))
        if kwh <= 0:
            empty += 1
            continue
        sessions.append({
            "id": f"{serial}:{s.get('transactionId')}",
            "start": start, "stop": stop, "kwh": kwh,
            "minutes": _minutes(s.get("duration"), start, stop),
            "mode": s.get("chargingMode") or "",
            "guest": bool(s.get("isGuestSession")),
        })
    sessions.sort(key=lambda r: r["start"], reverse=True)
    return sessions, empty


def parse_public_sessions(body):
    body = (body or {}).get("payload") or body or {}
    out = []
    for s in body.get("chargingHistorySessions") or []:
        start, stop = _parse_ts(s.get("start")), _parse_ts(s.get("end"))
        if not start:
            continue
        place = ", ".join(str(p) for p in (s.get("location"), s.get("city")) if p)
        out.append({
            "start": start, "stop": stop, "kwh": _num(s.get("kWh")),
            "minutes": _minutes(s.get("duration"), start, stop),
            "cost": _num(s.get("grossAmount")) if s.get("grossAmount") is not None else None,
            "currency": str(s.get("currency") or "")[:8],
            "place": place[:120], "address": str(s.get("address") or "")[:160],
        })
    out.sort(key=lambda r: r["start"], reverse=True)
    return out


def fetch_home(client, vin=None):
    """All wallbox sessions on the account. Returns (boxes, sessions, empty_count)."""
    boxes = client.get("/v1/home-charging/charge-boxes", vin=vin).get("payload") or []
    seen, empty_total, serials = {}, 0, []
    for box in boxes:
        serial = str((box or {}).get("serialNumber") or "")
        if not _SERIAL_RE.match(serial):
            continue
        serials.append(serial)
        counted = 0
        for page in range(MAX_PAGES):                 # pages are zero-based
            payload = client.get(
                f"/v1/home-charging/charge-boxes/{serial}/charging-sessions-history",
                vin=vin, params={"page": page, "pageSize": 100}).get("payload") or {}
            rows = payload.get("data") or []
            sessions, empty = parse_home_sessions(payload, serial)
            empty_total += empty
            for row in sessions:
                seen[row["id"]] = row
            counted += len(rows)
            total = ((payload.get("metadata") or {}).get("pagination") or {}).get("totalCount")
            if not rows or len(rows) < 100 or (total is not None and counted >= total):
                break
    sessions = sorted(seen.values(), key=lambda r: r["start"], reverse=True)
    return serials, sessions, empty_total


def fetch_public(client, vin=None):
    """Public charging sessions of the last year, plus whether a contract exists."""
    active = None
    try:
        state = client.get("/v1/poi-service/pois/contract/state", vin=vin)
        state = state.get("payload") or state
        active = bool(state.get("active"))
    except EvApiError:
        pass
    sessions = parse_public_sessions(
        client.get("/v1/poi-service/public-charging/history", vin=vin,
                   params={"months": PUBLIC_MONTHS}))
    return active, sessions


def _first_vin(client):
    """Most calls take the VIN in a header. Best effort: carry on without one."""
    try:
        for v in client.get("/v2/vehicle/guid").get("payload") or []:
            if (v or {}).get("vin"):
                return v["vin"]
    except EvApiError:
        pass
    return None


def monthly(sessions, tz):
    """[{month: 'YYYY-MM', kwh, count}] newest first, grouped in the user's zone."""
    buckets = {}
    for s in sessions:
        key = s["start"].astimezone(tz).strftime("%Y-%m")
        b = buckets.setdefault(key, {"month": key, "kwh": 0.0, "count": 0})
        b["kwh"] += s["kwh"]
        b["count"] += 1
    return [buckets[k] for k in sorted(buckets, reverse=True)]


def load(username, password, tz_name):
    """Everything the page needs. Home and public parts fail independently."""
    http = requests.Session()
    token, account = login(username, password, http)
    client = ToyotaReadOnly(token, account, tz_name, http)
    vin = _first_vin(client)

    result = {"home": None, "home_error": False, "public": None, "public_error": False}
    try:
        serials, sessions, empty = fetch_home(client, vin)
        result["home"] = {"boxes": len(serials), "sessions": sessions, "empty": empty}
    except (EvApiError, requests.RequestException):
        result["home_error"] = True
    try:
        active, sessions = fetch_public(client, vin)
        result["public"] = {"contract": active, "sessions": sessions}
    except (EvApiError, requests.RequestException):
        result["public_error"] = True
    return result
