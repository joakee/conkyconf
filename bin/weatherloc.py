"""Where the weather card is, and which BOM products cover it.

Imported by bin/weather.py on the refresh path only (never on a cache render),
so nothing here runs more than once per fetch.

Location
--------
WEATHER_LOCATION picks where the coordinates come from:

  auto (default)  IP geolocation (ipinfo.io, then ipapi.co as a fallback).
                  Cached for WEATHER_GEO_TTL seconds (default 3600), but
                  looked up again at once if the default route changes -- a
                  new network is the usual sign the machine has moved. A
                  failed lookup keeps the last good location.
  LAT,LON         a fixed point, e.g. "-31.95,115.86".

WEATHER_LAT and WEATHER_LON, both set, are the same as a fixed LAT,LON.

IP geolocation is only as good as the ISP's address registry. Australian
consumer connections often resolve to the capital city of the state, or to
wherever the ISP's gateway is, so a fixed LAT,LON is better when the card
must be exact. A VPN moves the card to the VPN exit.

BOM coverage
------------
The nearest open BOM automatic weather station with a WMO id is found from
the Bureau's station list (reg.bom.gov.au, product IDCJMC0014), and the
nearest town/metro precis forecast area from the state forecast products.
Precis areas carry no coordinates, so each is placed at the BOM station that
shares its name; the few that have no such station (~8%) are simply never
picked, and the next-nearest area is used instead.

Both are rebuilt into a small index cached for 30 days. Outside Australia, or
further than MAX_OBS_KM / MAX_AREA_KM from anything the Bureau covers, the
caller falls back to Open-Meteo.
"""

import json
import math
import os
import re
import time

GEO_TTL = int(os.environ.get("WEATHER_GEO_TTL", "3600"))
INDEX_TTL = 30 * 86400

# Further than this and the station is not "the weather here" any more.
MAX_OBS_KM = 50
MAX_AREA_KM = 50

STATIONS_URL = "https://reg.bom.gov.au/climate/data/lists_by_element/stations.txt"
FWO = "https://www.bom.gov.au/fwo/"

# Observation product per state in the station list. Canberra's stations are
# listed under NSW, and IDN60801 carries them.
OBS_PRODUCT = {
    "WA": "IDW60801", "NSW": "IDN60801", "VIC": "IDV60801", "QLD": "IDQ60801",
    "SA": "IDS60801", "TAS": "IDT60801", "NT": "IDD60801",
}

# Precis forecast products per state: the capital's metropolitan product(s)
# first, since only those carry the UV alert, then the statewide town product.
# An area listed in both (Perth is) resolves to the metro one.
PRECIS_PRODUCTS = {
    "WA": ["IDW12300", "IDW14199"],
    "NSW": ["IDN10064", "IDN10035", "IDN11060"],
    "VIC": ["IDV10450", "IDV10753"],
    "QLD": ["IDQ10095", "IDQ11295"],
    "SA": ["IDS10034", "IDS10044"],
    "TAS": ["IDT13600", "IDT16710"],
    "NT": ["IDD10150", "IDD10207"],
}

GEO_SOURCES = ("https://ipinfo.io/json", "https://ipapi.co/json/")


def _paths(cache_dir):
    return (os.path.join(cache_dir, "location.json"),
            os.path.join(cache_dir, "bom-index.json"))


def index_path(cache_dir):
    return _paths(cache_dir)[1]


def _load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


def _save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 12742 * math.asin(math.sqrt(a))


def route_fingerprint():
    """The default route(s) as interface + gateway. Changes when the machine
    joins a different network, which is when a cached IP location goes
    stale."""
    try:
        with open("/proc/net/route") as f:
            next(f)
            rows = [line.split() for line in f]
        return ",".join(sorted(f"{r[0]}:{r[2]}" for r in rows
                               if len(r) > 2 and r[1] == "00000000"))
    except Exception:
        return ""


def _fixed():
    spec = os.environ.get("WEATHER_LOCATION", "auto").strip().lower()
    if spec not in ("", "auto"):
        lat, lon = (float(x) for x in spec.split(","))
        return {"lat": lat, "lon": lon, "src": "fixed"}
    lat, lon = os.environ.get("WEATHER_LAT"), os.environ.get("WEATHER_LON")
    if lat and lon:
        return {"lat": float(lat), "lon": float(lon), "src": "fixed"}
    return None


def _geolocate(get, timeout):
    err = None
    for url in GEO_SOURCES:
        try:
            d = json.loads(get(url, timeout))
            if "loc" in d:
                lat, lon = (float(x) for x in d["loc"].split(","))
            else:
                lat, lon = float(d["latitude"]), float(d["longitude"])
            return {
                "lat": lat, "lon": lon,
                "city": d.get("city") or "",
                "region": d.get("region") or "",
                "country": (d.get("country_code") or d.get("country") or "").upper(),
                "src": url.split("/")[2],
            }
        except Exception as exc:
            err = exc
    raise RuntimeError(f"geolocation failed: {err}")


def locate(cache_dir, get, timeout, force=False):
    """Current location as {lat, lon, city?, region?, country?, src}."""
    fixed = _fixed()
    if fixed:
        return fixed
    path, _ = _paths(cache_dir)
    cached = _load(path)
    route = route_fingerprint()
    fresh = (
        cached
        and not force
        and cached.get("route") == route
        and time.time() - cached.get("t", 0) < GEO_TTL
    )
    if fresh:
        return cached
    try:
        loc = _geolocate(get, timeout)
    except Exception:
        if cached:
            return cached
        raise
    loc["t"] = time.time()
    loc["route"] = route
    _save(path, loc)
    return loc


# ── BOM index ─────────────────────────────────────────────────

def _norm(s):
    s = re.sub(r"[^A-Z0-9 ]", " ", s.upper())
    return " ".join(s.split())


def _parse_stations(text):
    """Fixed-width rows of IDCJMC0014. Returns every station (open or not) as
    (name, state, lat, lon, wmo, open)."""
    out = []
    for line in text.splitlines():
        if not re.match(r"^ *\d{6} ", line):
            continue
        try:
            out.append((
                line[14:55].strip(),
                line[105:109].strip(),
                float(line[71:80]),
                float(line[80:90]),
                line.split()[-1],
                line[63:71].strip() == "..",
            ))
        except ValueError:
            continue
    return out


def _build_index(get, timeout):
    import xml.etree.ElementTree as ET

    stations = _parse_stations(get(STATIONS_URL, timeout).decode("latin-1"))
    obs = [
        [wmo, name, sta, lat, lon]
        for name, sta, lat, lon, wmo, is_open in stations
        if is_open and wmo.isdigit() and sta in OBS_PRODUCT
    ]
    if not obs:
        raise ValueError("BOM station list is empty")

    # Name -> coordinates, per state. An exact name match wins; otherwise a
    # station whose name starts with the area's (BROOME -> BROOME AIRPORT),
    # open ones first.
    by_state = {}
    for name, sta, lat, lon, wmo, is_open in stations:
        by_state.setdefault(sta, []).append((_norm(name), lat, lon, is_open))

    def place(desc, sta):
        # The median of every station sharing the area's name, open or long
        # closed: a town accumulates gauges all over itself over a century,
        # so the median lands near its middle where any one station (PERTH
        # AIRPORT, say) may be 10 km out. An exact name match is taken alone.
        d = re.sub(r" (MO|AIRPORT|AERO)$", "", _norm(desc))
        exact, prefix = [], []
        for n, lat, lon, _is_open in by_state.get(sta, ()):
            if n == d:
                exact.append((lat, lon))
            elif n.startswith(d + " "):
                prefix.append((lat, lon))
        pts = exact or prefix
        if not pts:
            return None

        def median(xs):
            xs = sorted(xs)
            return xs[len(xs) // 2]

        return median(p[0] for p in pts), median(p[1] for p in pts)

    areas = []
    for sta, products in PRECIS_PRODUCTS.items():
        for order, product in enumerate(products):
            try:
                root = ET.fromstring(get(f"{FWO}{product}.xml", timeout))
            except Exception:
                continue
            for a in root.iter("area"):
                if a.get("type") != "location":
                    continue
                at = place(a.get("description") or "", sta)
                if at:
                    areas.append([product, a.get("description"), sta,
                                  at[0], at[1], order])
    return {"t": time.time(), "obs": obs, "areas": areas}


def index(cache_dir, get, timeout):
    _, path = _paths(cache_dir)
    cached = _load(path)
    if cached and time.time() - cached.get("t", 0) < INDEX_TTL:
        return cached
    try:
        idx = _build_index(get, timeout)
    except Exception:
        if cached:
            return cached
        raise
    _save(path, idx)
    return idx


def bom_sites(idx, lat, lon):
    """BOM coverage for a point: (stations, area).

    stations is up to three candidate observation feeds, nearest first, as
    (url, name, km); the caller takes the first that answers. area is the
    nearest precis area as (product url, area description), or None.
    """
    near = sorted(
        (km(lat, lon, s[3], s[4]), s) for s in idx.get("obs", ())
    )
    stations = [
        (f"{FWO}{OBS_PRODUCT[s[2]]}/{OBS_PRODUCT[s[2]]}.{s[0]}.json", s[1], d)
        for d, s in near[:3]
        if d <= MAX_OBS_KM
    ]
    area = None
    best = None
    for product, desc, _sta, alat, alon, order in idx.get("areas", ()):
        key = (round(km(lat, lon, alat, alon), 1), order)
        if key[0] <= MAX_AREA_KM and (best is None or key < best):
            best, area = key, (f"{FWO}{product}.xml", desc)
    return stations, area
