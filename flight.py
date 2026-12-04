"""Közeli reptér keresése és Google Flights link (csak közvetlen járat BUD/DEB-ről)."""
import json, math, os, re, urllib.parse, urllib.request
from pathlib import Path

AIRPORTS = json.loads((Path(__file__).parent / "airports.json").read_text())
MAX_KM = 60  # légvonalban, ez kb. 1 óra autóval


def _km(a, b, c, d):
    p = math.pi / 180
    h = math.sin((c - a) * p / 2) ** 2 + math.cos(a * p) * math.cos(c * p) * math.sin((d - b) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))


def _nominatim(q):
    u = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode({"q": q, "format": "json", "limit": 1})
    r = json.load(urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "hotelfigyelo/1.0"}), timeout=20))
    return (float(r[0]["lat"]), float(r[0]["lon"])) if r else None


async def locate(pg, hotel, country):
    """(lat, lon) a hotelhez: előbb OpenStreetMap, aztán Google Maps."""
    try:
        r = _nominatim(f"{hotel}, {country}")
        await pg.wait_for_timeout(1100)
        if r:
            return r
    except Exception:
        pass
    try:
        await pg.goto("https://www.google.com/maps/search/" + urllib.parse.quote(f"{hotel} {country}") + "?hl=en")
        if "consent.google" in pg.url:
            await pg.get_by_role("button", name="Reject all").first.click()
        for _ in range(20):
            m = re.search(r"@(-?\d+\.\d+),(-?\d+\.\d+)", pg.url)
            if m and "/place/" in pg.url:
                return float(m.group(1)), float(m.group(2))
            await pg.wait_for_timeout(500)
    except Exception:
        pass
    return None


def airports_near(lat, lon):
    """A közeli repterek, ahova van közvetlen járat, közelség szerint."""
    out = [(round(_km(lat, lon, a["lat"], a["lon"])), k, a) for k, a in AIRPORTS.items()]
    return sorted(o for o in out if o[0] <= MAX_KM)


def link(org, dst, ci, co, adults=2, children=2):
    q = f"Flights to {dst} from {org} on {ci} through {co} nonstop {adults} adults {children} children"
    return "https://www.google.com/travel/flights?hl=en&gl=hu&curr=HUF&q=" + urllib.parse.quote(q)


_CACHE = {}  # kulcs "org|dst|ci|co" -> {"v": [ár, légitársaság] | None, "d": lekérdezés napja}
CACHE_DAYS = 3
BUDGET = {"left": int(os.environ.get("SERP_BUDGET", "3"))}  # SerpApi hívás / város / futás


def load_cache(data):
    import datetime as _dt
    today = _dt.date.today()
    _CACHE.clear()
    _CACHE.update({k: v for k, v in data.items()
                   if (today - _dt.date.fromisoformat(v["d"])).days < CACHE_DAYS})


def price(org, dst, ci, co, adults=2, children=2):
    """Legolcsóbb közvetlen oda-vissza ár (összesen, minden utasra) SerpApi-val: (ár, légitársaság) vagy None."""
    key = os.environ.get("SERPAPI_KEY")
    if not key:
        return None
    k = f"{org}|{dst}|{ci}|{co}"
    if k in _CACHE:
        v = _CACHE[k]["v"]
        return tuple(v) if v else None
    if BUDGET["left"] <= 0:
        raise RuntimeError("nincs több SerpApi keret erre a futásra")
    BUDGET["left"] -= 1
    if True:
        q = {"engine": "google_flights", "departure_id": org, "arrival_id": dst, "outbound_date": str(ci),
             "return_date": str(co), "type": 1, "adults": adults, "children": children, "stops": 1,
             "currency": "HUF", "hl": "en", "gl": "hu", "api_key": key}
        r = json.load(urllib.request.urlopen("https://serpapi.com/search.json?" + urllib.parse.urlencode(q), timeout=60))
        best = None
        for f in r.get("best_flights", []) + r.get("other_flights", []):
            if f.get("price") and len(f.get("flights", [])) == 1 and (not best or f["price"] < best[0]):
                best = (f["price"], f["flights"][0].get("airline", ""))
        import datetime as _dt
        _CACHE[k] = {"v": list(best) if best else None, "d": _dt.date.today().isoformat()}
    return best
