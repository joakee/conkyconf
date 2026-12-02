"""Where the weather card is, and which BOM products cover it.

Imported by bin/weather.py on the refresh path only (never on a cache render),
so nothing here runs more than once per fetch.

Location
--------
WEATHER_LOCATION picks where the coordinates come from:

  auto (default)  look the location up, by the method WEATHER_GEOLOCATION
                  names (below). Cached for WEATHER_GEO_TTL seconds (default
                  3600), but looked up again at once if the default route
                  changes -- a new network is the usual sign the machine has
                  moved -- or the method is changed. A failed lookup keeps the
                  last good location.
  LAT,LON         a fixed point, e.g. "-31.95,115.86".

WEATHER_LAT and WEATHER_LON, both set, are the same as a fixed LAT,LON.

WEATHER_GEOLOCATION picks how "auto" looks the location up:

  ip (default)    IP geolocation: ipinfo.io, then ipapi.co as a fallback.
                  Only as good as the ISP's address registry. Australian
                  consumer connections often resolve to the capital city of
                  the state, or to wherever the ISP's gateway is, and a VPN
                  moves the card to the VPN exit.
  geoclue         the system's GeoClue service, which places the machine from
                  the Wi-Fi networks it can see (and GPS or a modem, where
                  there is one), so a VPN does not move it. It is only as good
                  as the Wi-Fi database GeoClue is configured with
                  (/etc/geoclue/geoclue.conf, beaconDB by default): where that
                  knows none of the visible networks, GeoClue itself falls
                  back to the IP address, VPN and all. If GeoClue fails
                  outright, this falls back to ip.

GeoClue serves only apps its config allows -- the package installs
/etc/geoclue/conf.d/90-conky-gruvbox-dark.conf for that -- and only while an
"agent" is registered for the session to vouch for them. GNOME and a few
other desktops run one; XFCE and most window managers do not. When none is
running, the demo agent GeoClue ships is started for the length of the
lookup and stopped again after it.

Place name
----------
The card is labelled with where it is, not with the BOM station it reads
from. A GeoClue fix good to GOOD_M, or a fixed LAT,LON, is turned into a
suburb by OpenStreetMap's Nominatim reverse geocoder
(nominatim.openstreetmap.org, ODbL). Only the coordinates rounded to three
decimals (~100 m) are sent, and each answer is cached, so it is asked once per
place, well inside Nominatim's usage policy. A coarser fix is named only down
to the city, since its suburb would be a guess; an IP location keeps the city
ipinfo.io gave. If no name can be had, the caller falls back to the station's.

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
import subprocess
import sys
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
REVERSE_URL = (
    "https://nominatim.openstreetmap.org/reverse?format=jsonv2"
    "&lat={lat:.3f}&lon={lon:.3f}&zoom={zoom}&accept-language=en"
)
# Nominatim address fields, most specific first, that name the place.
PLACE_KEYS = ("suburb", "town", "village", "hamlet", "city_district",
              "city", "municipality", "county")

METHOD = os.environ.get("WEATHER_GEOLOCATION", "ip").strip().lower() or "ip"

# GeoClue knows the card by this id: it is the section name in the conf.d
# file the package installs.
GEOCLUE_ID = "conky-gruvbox-dark"
DEMO_AGENT = "/usr/lib/geoclue-2.0/demos/agent"
# A fix this good (metres) is a Wi-Fi or GPS one, and ends the wait at once.
GOOD_M = 1000
# How long to wait, after a coarser first fix, for one that good.
SETTLE = 10
# The agents GeoClue's stock config whitelists, by executable name. Any one of
# them running for this user means there is no need to start the demo agent.
AGENTS = {"agent", "gnome-shell", "io.elementary.desktop.agent-geoclue2",
          "phosh", "lipstick"}


def _paths(cache_dir):
    return (os.path.join(cache_dir, "location.json"),
            os.path.join(cache_dir, "bom-index.json"))


def _places_path(cache_dir):
    return os.path.join(cache_dir, "places.json")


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


def geohash(lat, lon, n=6):
    """Standard geohash. Six characters is a ~1.2 x 0.6 km cell, the size
    the BOM website API keys its location forecasts by."""
    chars = "0123456789bcdefghjkmnpqrstuvwxyz"
    lat_r, lon_r = [-90.0, 90.0], [-180.0, 180.0]
    out, bits, ch, even = "", 0, 0, True
    while len(out) < n:
        rng, v = (lon_r, lon) if even else (lat_r, lat)
        mid = (rng[0] + rng[1]) / 2
        ch = ch * 2 + (v >= mid)
        rng[0 if v >= mid else 1] = mid
        even, bits = not even, bits + 1
        if bits == 5:
            out, bits, ch = out + chars[ch], 0, 0
    return out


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


def _agent_running():
    uid = os.getuid()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv0 = f.read().split(b"\0", 1)[0].decode(errors="replace")
        except OSError:
            continue
        name = os.path.basename(argv0)
        if name in AGENTS and (name != "agent" or "geoclue" in argv0):
            return True
    return False


def _geoclue(timeout):
    import gi

    gi.require_version("Geoclue", "2.0")
    from gi.repository import Geoclue, Gio, GLib

    agent = None
    if not _agent_running():
        if not os.access(DEMO_AGENT, os.X_OK):
            raise RuntimeError("no GeoClue agent running and no demo agent")
        agent = subprocess.Popen(
            [DEMO_AGENT], start_new_session=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        # GeoClue holds every client until an agent has registered, so give it
        # a moment to before asking.
        time.sleep(1)
    try:
        loop = GLib.MainLoop()
        cancel = Gio.Cancellable()
        out = {}

        # GeoClue answers first with whatever is quickest -- usually its
        # IP-based guess, ~25 km out -- and only updates the location a few
        # seconds later, once the Wi-Fi scan has been looked up. So a coarse
        # first fix is held on to while waiting, up to SETTLE seconds (and
        # within the overall timeout), for a GOOD_M one.
        def accuracy():
            return out["simple"].get_location().props.accuracy

        def settled():
            loop.quit()
            return False

        def updated(_simple, _pspec):
            if accuracy() <= GOOD_M:
                loop.quit()

        def done(_src, res):
            try:
                out["simple"] = Geoclue.Simple.new_finish(res)
            except Exception as exc:
                out["err"] = exc
                loop.quit()
                return
            if accuracy() <= GOOD_M:
                loop.quit()
                return
            out["simple"].connect("notify::location", updated)
            GLib.timeout_add(int(SETTLE * 1000), settled)

        def expire():
            out.setdefault("err", TimeoutError(f"no fix in {timeout} s"))
            cancel.cancel()
            loop.quit()
            return False

        Geoclue.Simple.new(GEOCLUE_ID, Geoclue.AccuracyLevel.EXACT, cancel, done)
        GLib.timeout_add(int(timeout * 1000), expire)
        loop.run()
        if "simple" not in out:
            raise RuntimeError(f"geoclue: {out.get('err')}")
        fix = out["simple"].get_location()
        return {
            "lat": fix.props.latitude,
            "lon": fix.props.longitude,
            # Metres. ~25 km means GeoClue knew none of the Wi-Fi networks
            # and went by the IP address instead.
            "accuracy": fix.props.accuracy,
            "how": fix.props.description or "",
            "src": "geoclue",
        }
    finally:
        if agent:
            agent.terminate()
            try:
                agent.wait(2)
            except subprocess.TimeoutExpired:
                agent.kill()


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
        and cached.get("method", "ip") == METHOD
        and time.time() - cached.get("t", 0) < GEO_TTL
    )
    if fresh:
        return cached
    loc = None
    if METHOD == "geoclue":
        try:
            loc = _geoclue(timeout)
        except Exception as exc:
            print(f"geoclue failed, using ip: {exc}", file=sys.stderr)
    try:
        loc = loc or _geolocate(get, timeout)
    except Exception:
        if cached:
            return cached
        raise
    loc["t"] = time.time()
    loc["route"] = route
    loc["method"] = METHOD
    _save(path, loc)
    return loc


def place_name(cache_dir, get, loc, timeout):
    """"Suburb, State" for a location from locate(), or None."""
    if loc.get("src") in [u.split("/")[2] for u in GEO_SOURCES]:
        name = ", ".join(x for x in (loc.get("city"), loc.get("region")) if x)
        return name or None
    fine = loc.get("src") == "fixed" or (loc.get("accuracy") or 1e9) <= GOOD_M
    zoom = 16 if fine else 10
    key = f"{loc['lat']:.3f},{loc['lon']:.3f},{zoom}"
    path = _places_path(cache_dir)
    places = _load(path) or {}
    if key in places:
        return places[key]
    d = json.loads(get(REVERSE_URL.format(lat=loc["lat"], lon=loc["lon"],
                                          zoom=zoom), timeout))
    addr = d.get("address") or {}
    here = next((addr[k] for k in PLACE_KEYS if addr.get(k)), None)
    if not here:
        return None
    name = ", ".join(x for x in (here, addr.get("state")) if x)
    places[key] = name
    # A handful of places is all a laptop visits; keep the newest 100.
    _save(path, dict(list(places.items())[-100:]))
    return name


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
