#!/usr/bin/env python3
"""Bureau of Meteorology -> conky markup for the gruvbox-dark weather widget.

The card follows the machine around: bin/weatherloc.py works out where it is
(IP geolocation by default, or a fixed point) and which BOM products cover
that spot. Two public BOM products, both over HTTPS and both carrying the
Bureau's standard copyright terms (http://www.bom.gov.au/other/copyright.shtml):

  observations  /fwo/IDx60801/IDx60801.<wmo>.json
                the nearest automatic weather station -- an actual
                thermometer, reporting every ~10 minutes. At home that is
                Perth Metro AWS (station 009225, WMO 94608).
  forecast      /fwo/<precis product>.xml
                the nearest town or metropolitan precis area, for the
                condition, min/max and (metro areas only) the UV alert: the
                AWS reports no present-weather field.

Not api.weather.bom.gov.au by default. That endpoint is the undocumented
backend for the Bureau's own website and every response it returns says
"You must not use, copy or share it". The products above are the publicly
published equivalents and carry no such restriction. Their finest forecast,
though, is the precis area -- a dozen or so places per capital -- where the
API has a forecast for every suburb (from the Bureau's gridded forecasts,
which are no longer on its anonymous FTP). WEATHER_FORECAST=bom-api opts in
to taking the condition, min/max and UV from the API for the card's own
location, once per refresh, falling back to the precis if it fails. That is
a choice for whoever runs the card to make with the Bureau's terms in mind,
so it is off unless asked for. Observations still come from the public
product above.

The hourly temperature row (next 12 h) and the 24 h rainfall graph come from
Open-Meteo's hourly
forecast (api.open-meteo.com, free for non-commercial use, CC BY 4.0), whose
default model blend for Australia includes the Bureau's own ACCESS-G. BOM's
only public hourly product is the gridded ADFD, which is GRIB -- far too heavy
for a desktop card. The series is taken at fetch time, so both run from the
last refresh onwards. They are drawn in Cairo by
lua/weather.lua from a Lua table this script drops in $XDG_RUNTIME_DIR, the
same arrangement as the batteries card; the text only reserves their space.

The same Open-Meteo request also brings current conditions and today's
min/max/UV. Those stand in for whatever BOM cannot give: everything, outside
Australia or far from any station; the UV, for the towns whose precis has no
UV alert.

Sun times are computed locally with the NOAA solar position algorithm. They
are pure astronomy -- latitude, longitude and the date -- so they need no
network. That is what made leaving wttr.in possible: bundling twilight times
with the weather was the only thing it did that BOM does not.

Prints the widget body on stdout for ${execpi}. Never blocks on the network:
the cache is always rendered immediately and a refresh is forked into the
background once it goes stale (or the machine joins another network), so a
slow or unreachable BOM shows the last good reading rather than freezing the
conky process.

Env:
  WEATHER_TTL       seconds before a refresh is triggered (default 900)
  WEATHER_LOCATION  "auto" (default: IP geolocation) or a fixed "LAT,LON"
  WEATHER_LAT       with WEATHER_LON, the same as a fixed WEATHER_LOCATION
  WEATHER_LON
  WEATHER_GEOLOCATION  how "auto" finds the location: "ip" (default) or
                    "geoclue"
  WEATHER_GEO_TTL   seconds a looked-up location is trusted (default 3600)
  WEATHER_FORECAST  "precis" (default) or "bom-api"; see above
  Any of these can also go in weather.conf beside widgets/, which is where
  they are meant to be set; the environment wins over the file.
  See bin/weatherloc.py for how the location and the BOM sites are found.

Pinning a station by hand, as before location lookup existed, still works:
setting WEATHER_WMO turns all of the above off and uses exactly
  WEATHER_WMO      station WMO id (e.g. 94608, Perth Metro)
  WEATHER_OBS_ID   observations product (default IDW60801, Western Australia)
  WEATHER_FCST_ID  precis forecast product (default IDW12300, Perth metro)
  WEATHER_AREA     forecast area within that product (default Perth)
"""

import datetime as dt
import fcntl
import json
import math
import os
import subprocess
import sys
import time


def _load_conf():
    """weather.conf, beside widgets/ (so ~/.config/conky/gruvbox-dark/), as
    KEY=value lines. Anything already in the environment wins over it."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                        "weather.conf")
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.split("#", 1)[0].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        value = value.strip().strip("'\"")
        if key.startswith("WEATHER_") and value:
            os.environ.setdefault(key, value)


_load_conf()

# The network modules (urllib, gzip, re, ElementTree) are imported inside
# fetch(): conky re-runs this every second to keep the refresh icon live, and
# urllib alone is ~20 ms of import that a cache-only render never needs.

TTL = int(os.environ.get("WEATHER_TTL", "900"))
# Legacy pinned-station mode; see the docstring.
WMO = os.environ.get("WEATHER_WMO")
OBS_ID = os.environ.get("WEATHER_OBS_ID", "IDW60801")
FCST_ID = os.environ.get("WEATHER_FCST_ID", "IDW12300")
AREA = os.environ.get("WEATHER_AREA", "Perth")

OBS_URL = f"https://www.bom.gov.au/fwo/{OBS_ID}/{OBS_ID}.{WMO}.json"
FCST_URL = f"https://www.bom.gov.au/fwo/{FCST_ID}.xml"
# Hourly: 25 points, the current hour then 24 more. Current and daily are the
# fallback for whatever BOM does not cover (see the docstring).
OPEN_METEO_URL = (
    "https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
    "&hourly=temperature_2m,precipitation&forecast_hours=25"
    "&current=temperature_2m,apparent_temperature,relative_humidity_2m,"
    "wind_speed_10m,weather_code,is_day"
    "&daily=temperature_2m_max,temperature_2m_min,uv_index_max&forecast_days=1"
    "&timeformat=unixtime&timezone=auto"
)
# Where the forecast comes from: "precis" (the default, BOM's public products)
# or "bom-api" (the BOM website's API; see the docstring).
FORECAST = os.environ.get("WEATHER_FORECAST", "precis").strip().lower()
BOM_API = "https://api.weather.bom.gov.au/v1"
# Where the card last was. Used as the hourly forecast's location while a
# pinned station's own coordinates are unknown.
HOME = (-31.95, 115.86)
UA = "conky-gruvbox-weather/1.0 (personal desktop widget)"

CACHE_DIR = os.path.join(
    os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
    "conky-gruvbox",
)
CACHE = os.path.join(CACHE_DIR, "weather.json")
LOCK = os.path.join(CACHE_DIR, "weather.lock")
# Present while the last manual refresh failed; cleared by any good fetch.
ERR = os.path.join(CACHE_DIR, "weather.err")

# The series lua/weather.lua draws. Rewritten only when it changes, though the
# render runs every second.
RUNDIR = os.path.join(
    os.environ.get("XDG_RUNTIME_DIR") or "/tmp", "conky-gruvbox"
)
GRAPHS = os.path.join(RUNDIR, "weather-graphs.lua")

# ── graph layout, in pixels ───────────────────────────────────
# Mirrored by lua/weather.lua; the two must agree or the curves will not sit in
# the space reserved for them here. The graphs are stacked at the bottom of the
# card, each a label line over a plot, and the rain one is left out entirely
# when no rain is forecast.
GRAPH_GAP = 8     # above each graph: from the table, or from the graph above
LABEL_H = 13      # the "temp" / "rain" label line
PLOT_H = 24
GRAPH_H = GRAPH_GAP + LABEL_H + PLOT_H
# Under the last graph: the hour ticks and the time labels on every 6th.
AXIS_H = 16
# Extra space under the hourly temperature rows when the rain graph follows.
TEMP_AFTER = 8
# Extra clearance between the table and the first graph. The graphs are drawn
# up from the bottom of the card, so only this file needs to know about it.
LEAD = 8
# conky charges a full line height for the line the ${voffset} itself sits on,
# so the reservation gives that back (as bin/batteries.py does).
LINE_H = 19

# A click refreshes in well under a second, which is shorter than conky's
# one-second render tick, so the "refreshing" icon would usually never be
# seen. Holding the lock this long gives the click visible acknowledgement.
MIN_SPIN = 1.5

FONT = "Maple Mono NF CN"

# Material Design Icons weather glyphs, by BOM forecast_icon_code. A tuple is
# (day, night). BOM's codes are a small fixed enum, which is why this can be a
# lookup instead of the substring matching the wttr.in condition text needed.
GLYPH = {
    1:  "\U000F0599",                          # sunny
    2:  "\U000F0594",                          # clear (night)
    3:  ("\U000F0595", "\U000F0F31"),          # partly cloudy
    4:  "\U000F0590",                          # cloudy
    6:  "\U000F0591",                          # haze
    8:  "\U000F0597",                          # light rain
    9:  "\U000F059D",                          # windy
    10: "\U000F0591",                          # fog
    11: "\U000F0597",                          # shower
    12: "\U000F0596",                          # rain
    13: "\U000F0591",                          # dust
    14: "\U000F0598",                          # frost
    15: "\U000F0598",                          # snow
    16: "\U000F0593",                          # storm
    17: "\U000F0597",                          # light shower
    18: "\U000F0596",                          # heavy shower
    19: "\U000F0898",                          # tropical cyclone
}
FALLBACK = ("\U000F0599", "\U000F0594")

# The BOM website API's icon descriptors, as the precis icon codes above.
API_ICON = {
    "sunny": 1, "clear": 2, "mostly_sunny": 3, "partly_cloudy": 3,
    "cloudy": 4, "hazy": 6, "haze": 6, "light_rain": 8, "windy": 9,
    "fog": 10, "shower": 11, "rain": 12, "dusty": 13, "dust": 13,
    "frost": 14, "snow": 15, "storm": 16, "light_shower": 17,
    "heavy_shower": 18, "tropical_cyclone": 19, "cyclone": 19,
}

# Open-Meteo's WMO weather codes, as (BOM icon code, text), so a fallback
# reading draws with the same glyphs as a BOM one.
WMO_CODE = {
    0: (1, "Clear"), 1: (3, "Mostly clear"), 2: (3, "Partly cloudy"),
    3: (4, "Cloudy"), 45: (10, "Fog"), 48: (10, "Fog"),
    51: (8, "Light drizzle"), 53: (8, "Drizzle"), 55: (8, "Drizzle"),
    56: (8, "Freezing drizzle"), 57: (8, "Freezing drizzle"),
    61: (8, "Light rain"), 63: (12, "Rain"), 65: (12, "Heavy rain"),
    66: (12, "Freezing rain"), 67: (12, "Freezing rain"),
    71: (15, "Light snow"), 73: (15, "Snow"), 75: (15, "Heavy snow"),
    77: (15, "Snow grains"), 80: (17, "Light showers"), 81: (11, "Showers"),
    82: (18, "Heavy showers"), 85: (15, "Snow showers"),
    86: (15, "Snow showers"), 95: (16, "Thunderstorm"),
    96: (16, "Thunderstorm"), 99: (16, "Thunderstorm"),
}


def uv_category(uv):
    """WHO categories, as the BOM UV alert words them."""
    return ("Low" if uv < 3 else "Moderate" if uv < 6 else "High" if uv < 8
            else "Very High" if uv < 11 else "Extreme")


def get(url, timeout):
    import gzip
    import urllib.request

    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return raw


def sites(timeout, force_geo, build_index=True):
    """Where to read from: (location, observation candidates, precis area).

    location is None in pinned-station mode, where the observation's own
    coordinates stand in for it. The candidates are (url, km) pairs, nearest
    first; the area is (product url, area description) or None."""
    if WMO:
        return None, [(OBS_URL, 0)], (FCST_URL, AREA)
    import weatherloc

    loc = weatherloc.locate(CACHE_DIR, get, timeout, force=force_geo)
    stations, area = [], None
    # Outside Australia there is nothing to find, so the index (a ~2.6 MB
    # station list) is not worth fetching. A fixed point has no country and
    # is simply measured against it.
    if loc.get("country") in (None, "", "AU"):
        try:
            if build_index or os.path.exists(weatherloc.index_path(CACHE_DIR)):
                idx = weatherloc.index(CACHE_DIR, get, timeout)
                found, area = weatherloc.bom_sites(idx, loc["lat"], loc["lon"])
                stations = [(url, d) for url, _name, d in found]
        except Exception as exc:
            print(f"no BOM index: {exc}", file=sys.stderr)
    return loc, stations, area


def observation(candidates, timeout):
    """The first candidate station that has a temperature, as (header, rec)."""
    for url, _ in candidates:
        try:
            obs = json.loads(get(url, timeout))["observations"]
            if obs["data"] and obs["data"][0].get("air_temp") is not None:
                return obs["header"][0], obs["data"][0]
        except Exception as exc:
            print(f"{url}: {exc}", file=sys.stderr)
    return None, None


def precis(url, name, timeout):
    """Condition, min/max and UV for one precis area."""
    import re
    import xml.etree.ElementTree as ET

    out = {"icon": None, "cond": "", "temp_min": None, "temp_max": None,
           "uv_index": None, "uv_category": None}
    root = ET.fromstring(get(url, timeout))
    found = False
    for area in root.iter("area"):
        if area.get("type") == "location" and area.get("description") == name:
            found = True
            period = next(iter(area), None)
            if period is not None:
                for el in period:
                    if el.get("type") == "forecast_icon_code":
                        out["icon"] = int(el.text)
                    elif el.get("type") == "precis":
                        out["cond"] = (el.text or "").strip().rstrip(".")
            # Whichever half-day has already happened is missing its
            # min/max (there is no "yesterday's high" to report late at
            # night), so take the first period that has both -- today's
            # while its max is still ahead of it, tomorrow's once it is
            # not.
            for p in area:
                pmin = pmax = None
                for el in p:
                    if el.get("type") == "air_temperature_minimum":
                        pmin = float(el.text)
                    elif el.get("type") == "air_temperature_maximum":
                        pmax = float(el.text)
                if pmin is not None and pmax is not None:
                    out["temp_min"], out["temp_max"] = pmin, pmax
                    break
        elif area.get("type") == "metropolitan":
            # The UV alert lives in this summary area, not the location
            # one, and drops off the same way once today's peak UV time
            # has passed. Only the capitals' metro products have one.
            for p in area:
                for el in p:
                    if el.get("type") != "uv_alert" or not el.text:
                        continue
                    m = re.search(r"reach (\d+)\s*\[([^\]]+)\]", el.text)
                    if m:
                        out["uv_index"] = int(m.group(1))
                        out["uv_category"] = m.group(2)
                if out["uv_index"] is not None:
                    break
    if not found:
        raise ValueError(f"no area {name!r} in {url}")
    return out


def bom_api(lat, lon, timeout):
    """Today's forecast for the point itself, from the BOM website's API.

    Opt-in (WEATHER_FORECAST=bom-api): see the docstring for why it is not the
    default. Returns the same fields as precis(), plus "area", the name BOM
    gives the location the forecast is for.
    """
    import weatherloc

    gh = weatherloc.geohash(lat, lon, 6)
    where = json.loads(get(f"{BOM_API}/locations/{gh}", timeout))["data"]
    days = json.loads(get(f"{BOM_API}/locations/{gh}/forecasts/daily",
                          timeout))["data"]
    if not days:
        raise ValueError(f"no daily forecast for {gh}")
    today = days[0]
    # Today's min and max normally both stay in the forecast all day (the
    # precis drops the min once it has passed); if one ever goes missing,
    # take the first day that has both, as precis() does.
    both = next((d for d in days
                 if d.get("temp_min") is not None
                 and d.get("temp_max") is not None), {})
    uv = today.get("uv") or {}
    category = (uv.get("category") or "").replace("_", " ").title() or None
    return {
        "icon": API_ICON.get(today.get("icon_descriptor")),
        "cond": (today.get("short_text") or "").strip().rstrip("."),
        "temp_min": both.get("temp_min"),
        "temp_max": both.get("temp_max"),
        "uv_index": uv.get("max_index"),
        "uv_category": category if uv.get("max_index") is not None else None,
        "area": where.get("name") or gh,
    }


def fetch(timeout, force_geo=False, build_index=True):
    """Pull everything and replace the cache atomically. Raises on failure,
    which leaves the previous good reading in place."""
    prev = previous()
    loc, candidates, area = sites(timeout, force_geo, build_index)
    head, rec = observation(candidates, timeout)

    if loc:
        lat, lon = loc["lat"], loc["lon"]
    elif rec and rec.get("lat") is not None:
        lat, lon = rec["lat"], rec["lon"]
    else:
        lat, lon = HOME

    # Open-Meteo is the hourly graphs everywhere and the whole card where BOM
    # has no station. Losing it should cost only the graphs while BOM is up.
    try:
        om = json.loads(get(OPEN_METEO_URL.format(lat=lat, lon=lon), timeout))
    except Exception as exc:
        if rec is None:
            raise
        print(f"open-meteo: {exc}", file=sys.stderr)
        om = {}
    cur = om.get("current") or {}
    day = {k: (v or [None])[0] for k, v in (om.get("daily") or {}).items()}

    if rec is None and cur.get("temperature_2m") is None:
        raise ValueError("no observation from BOM or Open-Meteo")

    # Carry the forecast forward over a failed fetch only while it is still
    # for the same place: the forecast changes a few times a day, the place
    # can change with every refresh.
    same_place = (
        prev.get("lat") is not None
        and abs(prev["lat"] - lat) < 0.05 and abs(prev["lon"] - lon) < 0.05
    )
    fc = None
    # The API covers Australia only; a rough box keeps a fixed point abroad
    # (which has no country to go by) from asking it.
    in_au = -44.5 <= lat <= -9 and 112 <= lon <= 154.5
    if FORECAST == "bom-api" and in_au:
        try:
            fc = bom_api(lat, lon, timeout)
            area = (None, fc.pop("area"))
        except Exception as exc:
            print(f"bom-api: {exc}", file=sys.stderr)
    if fc is None and area:
        try:
            fc = precis(area[0], area[1], timeout)
        except Exception as exc:
            print(f"precis: {exc}", file=sys.stderr)
            if same_place and prev.get("area") == area[1]:
                fc = {k: prev.get(k) for k in (
                    "icon", "cond", "temp_min", "temp_max",
                    "uv_index", "uv_category")}
    if fc is None:
        fc = {"icon": None, "cond": "",
              "temp_min": day.get("temperature_2m_min"),
              "temp_max": day.get("temperature_2m_max"),
              "uv_index": None, "uv_category": None}
    # Some precis areas go without a condition for part of the day; fill
    # the gap from Open-Meteo rather than leave the line blank.
    if fc.get("icon") is None or not fc.get("cond"):
        code = WMO_CODE.get(cur.get("weather_code"))
        if code:
            icon = 2 if code[0] == 1 and cur.get("is_day") == 0 else code[0]
            if fc.get("icon") is None:
                fc["icon"] = icon
            if not fc.get("cond"):
                fc["cond"] = code[1]
    if fc.get("uv_index") is None and day.get("uv_index_max") is not None:
        uv = round(day["uv_index_max"])
        fc["uv_index"], fc["uv_category"] = uv, uv_category(uv)

    # Labelled with where the card is, falling back to the station's name.
    place = None
    if loc:
        import weatherloc

        try:
            place = weatherloc.place_name(CACHE_DIR, get, loc, timeout)
        except Exception as exc:
            print(f"place name: {exc}", file=sys.stderr)

    if rec is not None:
        where = place or ", ".join(
            x for x in (rec.get("name"), head.get("state")) if x
        )
        data = {
            "loc": where,
            "temp": rec["air_temp"],
            "feels": rec.get("apparent_t"),
            "humidity": rec.get("rel_hum"),
            "wind_spd": rec.get("wind_spd_kmh"),
            "obs_local": rec.get("local_date_time_full", ""),
            "station": (rec.get("name") or "") + " " + str(rec.get("wmo") or ""),
        }
    else:
        where = place or f"{lat:.2f}, {lon:.2f}"
        t = cur.get("time")
        data = {
            "loc": where,
            "temp": round(cur["temperature_2m"], 1),
            "feels": cur.get("apparent_temperature"),
            "humidity": cur.get("relative_humidity_2m"),
            "wind_spd": cur.get("wind_speed_10m"),
            "obs_local": (dt.datetime.fromtimestamp(t).strftime("%Y%m%d%H%M%S")
                          if t else ""),
            "station": "open-meteo",
        }
    data.update(fc)
    data.update({
        "lat": lat, "lon": lon,
        "area": area[1] if area else None,
        "src": (loc or {}).get("src", "pinned"),
        "route": (loc or {}).get("route"),
        # A first paint taken before the BOM index existed; refreshed at once.
        "provisional": not build_index and rec is None and loc is not None
        and loc.get("country") in (None, "", "AU"),
    })

    # Like the precis, the graphs are a nice-to-have: keep the last good
    # series rather than losing the graphs to one failed request.
    try:
        data["hourly"] = hourly(om["hourly"])
    except Exception:
        data["hourly"] = prev.get("hourly") if same_place else None
    tmp = CACHE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, CACHE)
    return data


def previous():
    """The cache as it stands, or {}."""
    try:
        with open(CACHE) as f:
            return json.load(f)
    except Exception:
        return {}


def hourly(h):
    rows = [
        (t, temp, rain or 0.0)
        for t, temp, rain in zip(
            h["time"], h["temperature_2m"], h["precipitation"]
        )
        if temp is not None
    ]
    if len(rows) < 2:
        raise ValueError("hourly forecast is empty")
    return {
        "time": [r[0] for r in rows],
        "temp": [r[1] for r in rows],
        "rain": [r[2] for r in rows],
    }


def solar(lat, lon, tz_offset_hours, date):
    """NOAA solar position. Returns local clock minutes for dawn, sunrise,
    solar noon, sunset and dusk. Twilight is the civil definition (-6 deg)."""
    jd = date.toordinal() + 1721424.5
    t = (jd - 2451545.0) / 36525.0
    L0 = (280.46646 + t * (36000.76983 + t * 0.0003032)) % 360
    M = 357.52911 + t * (35999.05029 - 0.0001537 * t)
    e = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)
    Mr = math.radians(M)
    C = (
        math.sin(Mr) * (1.914602 - t * (0.004817 + 0.000014 * t))
        + math.sin(2 * Mr) * (0.019993 - 0.000101 * t)
        + math.sin(3 * Mr) * 0.000289
    )
    omega = math.radians(125.04 - 1934.136 * t)
    lam = L0 + C - 0.00569 - 0.00478 * math.sin(omega)
    eps = 23 + (26 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60) / 60
    eps += 0.00256 * math.cos(omega)
    decl = math.degrees(
        math.asin(math.sin(math.radians(eps)) * math.sin(math.radians(lam)))
    )
    y = math.tan(math.radians(eps / 2)) ** 2
    L0r = math.radians(L0)
    eot = 4 * math.degrees(
        y * math.sin(2 * L0r)
        - 2 * e * math.sin(Mr)
        + 4 * e * y * math.sin(Mr) * math.cos(2 * L0r)
        - 0.5 * y * y * math.sin(4 * L0r)
        - 1.25 * e * e * math.sin(2 * Mr)
    )
    noon = 720 - 4 * lon - eot + tz_offset_hours * 60

    def ha(alt):
        la, de = math.radians(lat), math.radians(decl)
        c = (math.cos(math.radians(90 - alt)) - math.sin(la) * math.sin(de)) / (
            math.cos(la) * math.cos(de)
        )
        return math.degrees(math.acos(max(-1.0, min(1.0, c))))

    return {
        "dawn": noon - 4 * ha(-6),
        "sunrise": noon - 4 * ha(-0.833),
        "zenith": noon,
        "sunset": noon + 4 * ha(-0.833),
        "dusk": noon + 4 * ha(-6),
    }


def refreshing():
    """True while a --refresh holds the lock."""
    try:
        with open(LOCK, "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except OSError:
        return True


def hm(minutes):
    m = int(round(minutes)) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def safe(s):
    """conky re-parses execpi output, so strip anything that could look like
    markup before it reaches the terminal."""
    return "".join(c for c in str(s) if c not in "${}").strip()


def header(glyph, right=""):
    return (
        f"${{color1}}${{font {FONT}:size=10}}{glyph}${{font}}  "
        f"${{color5}}${{font {FONT}:size=8}}WEATHER"
        f"${{alignr}}{right}${{font}}"
    )


def graphs(hourly):
    """Write the series for lua/weather.lua and return the height to reserve.

    Temperature always shows when there is a forecast at all; rain only when
    some hour of it is above zero, since a flat line at 0 says nothing the
    absence of the graph does not.
    """
    times = (hourly or {}).get("time") or []
    temps = (hourly or {}).get("temp") or []
    rains = (hourly or {}).get("rain") or []
    shown = []
    if len(temps) >= 2 and len(times) == len(temps):
        # Not a curve: lua/weather.lua lays the next 12 hours out as columns,
        # each hour over its forecast, and the block needs no label of its own.
        shown.append(("temp", temps, ""))
        if any(r > 0 for r in rains):
            shown.append(("rain", rains,
                          f"peak {max(rains):g} mm/h · {sum(rains):.1f} mm"))

    def num(v):
        return f"{v:g}"

    # t0 is the first point's unix time, which the hour ticks are labelled
    # from; the points are an hour apart.
    t0 = f"  t0 = {times[0]},\n" if shown else ""
    body = "return {\n" + t0 + "".join(
        f"  {{ kind = '{kind}', label = '{label}', "
        f"v = {{ {', '.join(num(v) for v in vals)} }} }},\n"
        for kind, vals, label in shown
    ) + "}\n"
    try:
        with open(GRAPHS) as f:
            same = f.read() == body
    except OSError:
        same = False
    if not same:
        os.makedirs(RUNDIR, exist_ok=True)
        with open(GRAPHS + ".tmp", "w") as f:
            f.write(body)
        os.replace(GRAPHS + ".tmp", GRAPHS)
    # Only a curve (the rain graph) has the time axis under it.
    curve = any(kind != "temp" for kind, _, _ in shown)
    extra = AXIS_H + TEMP_AFTER if curve else 0
    return len(shown) * GRAPH_H + extra + (LEAD if shown else 0)


def main():
    os.makedirs(CACHE_DIR, exist_ok=True)

    if len(sys.argv) > 1 and sys.argv[1] == "--refresh":
        # Refresh now, ignoring the TTL, and report success through the exit
        # status. Used both by the stale-cache background refresh and by a
        # click on the widget's refresh icon (lua/weather.lua). A click also
        # looks the location up again, since "I have just moved" is the
        # likeliest reason to click; the background one (--auto) trusts the
        # cached location until it expires or the network changes. If a refresh
        # is already in flight this one is redundant and just leaves --
        # renders run every second, so a blocking lock would queue up a
        # fetch per render for as long as BOM was slow.
        with open(LOCK, "w") as lk:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return 0
            t0 = time.monotonic()
            try:
                fetch(20, force_geo="--auto" not in sys.argv)
                ok = True
            except Exception as exc:
                print(f"refresh failed: {exc}", file=sys.stderr)
                ok = False
            time.sleep(max(0.0, MIN_SPIN - (time.monotonic() - t0)))
            if ok:
                try:
                    os.unlink(ERR)
                except FileNotFoundError:
                    pass
            else:
                with open(ERR, "w"):
                    pass
        return 0 if ok else 1

    age = None
    if os.path.exists(CACHE):
        age = dt.datetime.now().timestamp() - os.stat(CACHE).st_mtime

    data = None
    if age is None:
        # Nothing to show at all: one short synchronous fetch, so the widget is
        # populated on first paint rather than blank for a whole interval. It
        # skips building the BOM station index (a few MB), so it may come
        # from Open-Meteo alone; the background refresh below fixes that up.
        try:
            data = fetch(8, build_index=False)
            age = 0
        except Exception:
            pass

    if data is None:
        try:
            with open(CACHE) as f:
                data = json.load(f)
        except Exception:
            data = None

    stale = age is None or age >= TTL or (data or {}).get("provisional")
    if not stale and data and data.get("route") is not None:
        # Joined another network: the place may have changed, so do not wait
        # out the TTL. Only an IP-located card records a route.
        import weatherloc

        stale = weatherloc.route_fingerprint() != data["route"]
    if stale and not refreshing():
        # Detached refresh. Output must be discarded or execpi waits on us.
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--refresh", "--auto"],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    if data is None:
        graphs(None)
        print(header("\U000F0590"))
        print("${voffset 2}${color5}waiting for weather")
        return 0

    now = dt.datetime.now().astimezone()
    lat = float(os.environ.get("WEATHER_LAT", data.get("lat") or -31.95))
    lon = float(os.environ.get("WEATHER_LON", data.get("lon") or 115.86))
    tz = now.utcoffset().total_seconds() / 3600.0
    sun = solar(lat, lon, tz, now.date())

    minutes = now.hour * 60 + now.minute
    day = sun["sunrise"] <= minutes < sun["sunset"]

    g = GLYPH.get(data.get("icon"), FALLBACK)
    if isinstance(g, tuple):
        g = g[0] if day else g[1]

    # The timestamp is the Bureau's observation time, not when we fetched it:
    # what matters is how old the reading is, not how old our copy is.
    # The icon is the button lua/weather.lua listens for: yellow sync glyph
    # while a refresh is running, red while the last one failed.
    if refreshing():
        icon = "${color3}\U000F04E6${color5}"
    elif os.path.exists(ERR):
        icon = "${color7}\U000F0450${color5}"
    else:
        icon = "\U000F0450"
    stamp = icon
    ts = data.get("obs_local", "")
    if len(ts) >= 12:
        stamp = f"{icon} {ts[8:10]}:{ts[10:12]}"

    temp = data.get("temp")
    feels = data.get("feels")
    cond = safe(data.get("cond") or "")
    loc = safe(data.get("loc") or "")
    humidity = data.get("humidity")
    tmin, tmax = data.get("temp_min"), data.get("temp_max")
    uv_index = data.get("uv_index")
    wind_spd = data.get("wind_spd")

    print(header(g, stamp))
    print(
        f"${{voffset 2}}${{color3}}${{font {FONT}:bold:size=15}}{temp:g}°C${{font}}"
        f"${{color5}}${{offset 8}}${{voffset -4}}"
        + (f"feels {feels:g}°C" if feels is not None else "")
        + "${voffset 4}"
    )
    print(f"${{voffset 2}}${{color2}}{cond}")
    print(f"${{color5}}${{font {FONT}:size=8}}{loc}${{font}}")
    # Two columns sharing each row: readings on the left (as many as BOM
    # gave us), sun times on the right (always all five). ${goto} places
    # both columns at fixed pixel offsets from the card's left edge, since
    # ${offset}/${alignr} only move relative to whatever came before and
    # can't hold a column steady when the left cell is sometimes absent.
    left_col = []
    if tmin is not None:
        left_col.append(("min", f"{tmin:g}°C"))
    if tmax is not None:
        left_col.append(("max", f"{tmax:g}°C"))
    if humidity is not None:
        left_col.append(("%rh", f"{humidity:g}%"))
    if uv_index is not None:
        left_col.append(("UV", f"{uv_index}"))
    if wind_spd is not None:
        left_col.append(("wind", f"{wind_spd:g} km/h"))

    right_col = [
        ("dawn", hm(sun["dawn"])),
        ("sunrise", hm(sun["sunrise"])),
        ("zenith", hm(sun["zenith"])),
        ("sunset", hm(sun["sunset"])),
        ("dusk", hm(sun["dusk"])),
    ]

    # ${goto} measures from the window's true left edge, not the inner
    # content box border_inner_margin carves out -- so it needs that margin
    # (widget-common.lua's M.PAD) added back in, or this column sits flush
    # against the frame while everything else respects the card's padding.
    PAD = 14
    LEFT_LABEL, LEFT_VAL, RIGHT_LABEL = PAD, PAD + 62, PAD + 168

    for i, (rlabel, rval) in enumerate(right_col):
        left = ""
        if i < len(left_col):
            llabel, lval = left_col[i]
            left = f"${{color5}}{llabel}${{goto {LEFT_VAL}}}${{color2}}{lval}"
        pre = "${voffset 4}" if i == 0 else ""
        print(
            f"{pre}${{goto {LEFT_LABEL}}}{left}"
            f"${{goto {RIGHT_LABEL}}}${{color5}}{rlabel}"
            f"${{alignr}}${{color2}}{rval}"
        )

    reserve = graphs(data.get("hourly"))
    if reserve:
        print("${voffset %d}" % max(0, reserve - LINE_H), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
