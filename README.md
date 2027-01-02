# Toyota Europe Order Tracker

> Know exactly where your car is — from the factory floor in Japan to your dealer's door. Community timestamps, live vessel tracking, and an interactive route map that Toyota's own app doesn't offer.

**Live:** [toyotatracking.vorupe.eu](https://toyotatracking.vorupe.eu)

---

## What it does

Toyota's official portal shows your order status but hides when each step happened, offers no community data, and can't be shared with family. This tracker fills every gap.

| Feature | Toyota official | This tracker |
|---|---|---|
| Order status | ✅ | ✅ |
| Car image | ✅ | ✅ |
| Step timestamps | ❌ | ✅ |
| Interactive route map | ❌ | ✅ |
| **Live vessel tracking** | ❌ | ✅ |
| Delay rates by country | ❌ | ✅ |
| Community step durations | ❌ | ✅ |
| Shareable public URL | ❌ | ✅ |
| Works for any EU country | ❌ | ✅ |
| Open source / verifiable | ❌ | ✅ |

---

## Vessel tracking

Once your car leaves the factory, the tracker automatically identifies which ship is carrying it and shows its live position on the map.

### How it works

The app keeps its own **ship log** (`ship_log.py`). About every half hour it asks [ShipInfo.net](https://shipinfo.net)'s free preview API where one of the 25 known Toyota carriers was last seen, and stores the answer in SQLite. Ships near Japan or Europe are asked about more often than ships at sea.

```
leftTheFactory date recorded
        ↓
Ship log: who was moored at the Toyota berth in Nagoya in the 6 days before?
        ↓
Drop ships that went to America, serve the other side of Europe, or were still loading
        ↓
🚢 Ship appears on the map, with any close runner-up named
```

The same happens for the feeder legs (Zeebrugge → Malmö → Paldiski and others), where the next hub the ship reached decides between candidates.

### Limits

- The log starts on **2 January 2027**. For earlier sailings, enter the ship's MMSI by hand.
- Free positions are at least 14 hours old. The API allows 60 requests a day; the app uses at most 57.
- A short port call can fall between two observations. Then no ship is shown rather than a guess.
- Only ships in `CARRIERS` in `ship_log.py` are watched, plus up to 8 car carriers typed in by visitors.

Data by [ShipInfo.net](https://shipinfo.net).

---

## Privacy

**Credentials are never stored.** Your Toyota email and password go directly to Toyota's API and are discarded immediately after the response.

Only anonymised statistics are saved per login:

| Saved | Not saved |
|---|---|
| Vehicle model | Email / username |
| Engine & transmission | Password |
| Destination country | Order ID |
| Current step status | Full name |
| Delayed / damage flags | VIN |
| Step transition dates | Dealer details |

Verify this yourself in [`save_stats()`](web.py).

The **Your EV stats** page stores nothing at all: charging history is fetched from Toyota, shown, and forgotten. It only reads (GET requests), so it cannot change anything on the car, the wallbox or the account, and it never wakes the car. See [`ev_stats.py`](ev_stats.py).

---

## Architecture

```
Git push → Jenkins (TrueNAS) → docker build + push → Docker Hub
                                                           ↓
                                               toyota-tracker (:8889)
                                                           ↑
                                           Cloudflared tunnel
                                                           ↑
                                     toyotatracking.vorupe.eu
```

### Stack

| Component | Technology |
|---|---|
| Web app | Python 3.11 / Flask |
| Toyota API client | [rmudingay/toyota](https://github.com/rmudingay/toyota) |
| Vessel detection | Own ship log, fed by the ShipInfo.net preview API |
| Database | SQLite (persistent Docker volume) |
| Map | Leaflet.js + CartoDB dark tiles |
| CI/CD | Jenkins on TrueNAS SCALE |
| Tunnel | Cloudflare Zero Trust |
| Registry | Docker Hub (`vaikis/toyota-tracker`) |

---

## Repository structure

```
toyota-tracker/
├── web.py              # Flask app — tracker UI, stats, vessel API, DB logic
├── ev_stats.py         # "Your EV stats" page — read-only charging history from Toyota
├── ship_log.py         # Ship log — vessel detection + position
├── tests/              # Offline tests, run by Jenkins in the built image
├── Dockerfile
├── Jenkinsfile         # CI/CD: build → test → push → deploy
├── docker-compose.yml  # Local development only
└── README.md
```

---

## Running locally

```bash
git clone https://github.com/Egyras/toyota-tracker.git
cd toyota-tracker

docker compose up --build
open http://localhost:8889
```

---

## CI/CD — Jenkins setup

Jenkins runs as a TrueNAS App with Docker socket access. Any push to `main` triggers a full redeploy within 60 seconds.

### Required credentials

| Credential ID | Type | Value |
|---|---|---|
| `dockerhub` | Username / Password | Docker Hub token for `vaikis` |

### Pipeline stages

```
Checkout → Build image → Test → Push to Docker Hub → Deploy on TrueNAS
```

---

## API endpoints

### Toyota (read-only, no official API)

| Endpoint | Purpose |
|---|---|
| `ssoms.toyota-europe.com/authenticate` | Authentication |
| `weblos.toyota-europe.com/leads/ordered` | Order list + `createdOn` |
| `cpb2cs.toyota-europe.com/api/orderTracker/user/{uuid}/orderStatus/{id}` | Order details, steps, delivery route |

"Your EV stats" page (for delivered cars; same My Toyota login, MyToyota app API, GET only):

| Endpoint | Purpose |
|---|---|
| `b2c-login.toyota-europe.com` | Sign-in, as the MyToyota app does |
| `ctpa-oneapi…/v1/home-charging/charge-boxes` | Wallboxes on the account |
| `ctpa-oneapi…/v1/home-charging/charge-boxes/{serial}/charging-sessions-history` | Home wallbox sessions (energy, times) |
| `ctpa-oneapi…/v1/poi-service/public-charging/history` | Public charging sessions (Toyota Charging Network contract only) |

Toyota does not expose step timestamps, vessel names, or real-time GPS via their API. All of those are derived by this tracker.

### Tracker (internal)

| Endpoint | Purpose |
|---|---|
| `GET /api/vessel-detect/{hash}` | Auto-detect vessel + live position (6h cache) |
| `POST /api/vessel-detect/{hash}?leg=zeebrugge` | Manual override, JSON body with `depart_date` or `mmsi` |
| `GET /api/vessel/{mmsi}` | Live position for known MMSI |
| `GET /stats/count` | Total tracked orders (nav badge) |
| `GET, POST /ev` | Your EV stats page (charging history; nothing stored) |

---

## Data accuracy notes

**Step dates** are approximate — Toyota's API exposes only `isVisited` flags, not timestamps. Dates are recorded the first time a user logs in while their order is at a given step. Accuracy improves with frequent logins.

**Vessel detection** is heuristic — it matches departure timing and European port history. Accuracy is high (~95%) for the Japan→Europe leg, and good for feeder legs when the visited date is known.

**Vessel position** is real-time AIS from MyShipTracking (terrestrial) with ShipFinder satellite fallback. Coverage gaps exist in open ocean between Japan and Singapore.

---

## Contributing

Issues and PRs welcome.

If you find a hidden Toyota API endpoint with step timestamps or vessel information — please open an issue immediately, that would be a game-changer.