Custom gruvbox-dark Conky desktop widget stack: rounded gruvbox-themed cards
for CPU, memory, weather, fuel prices, now-playing, and battery status, driven by Lua
drawing helpers and Python data-source scripts.

<img height="600" alt="image" src="https://github.com/user-attachments/assets/fbb91432-a957-4726-8d8b-b4aab1edbae2" />


## Layout

- `start.sh` — launches the widget stack.
- `widget-common.lua` — shared drawing/layout helpers used by all widgets.
- `lua/` — per-widget Lua rendering (`draw.lua`, `batteries.lua`, `nowplaying.lua`).
- `bin/` — Python data-source scripts (weather, fuel, battery, AirPods, now-playing,
  head/reflow window management, focus dimming).
- `widgets/` — individual widget `.conf` definitions (CPU, memory, weather,
  fuel, now-playing, batteries).
- `wayland/` — the same stack running under Wayland (Wayfire); see `wayland/README.md`.
- `attic/` — earlier/replaced versions kept for reference.
- `arch/` — Arch Linux package (`PKGBUILD`) and its `conky-gruvbox-dark` setup command.
- `alpine/` — Alpine Linux package (`APKBUILD`); it installs the same setup command from `arch/`.

## Installing on Arch

```sh
cd arch && makepkg -si      # Maple Mono NF CN comes from the AUR (maple-mono-nf-cn)
conky-gruvbox-dark install  # as your user: copies the stack to ~/.config/conky/gruvbox-dark,
                            # starts it at login, and starts it now
```

The package keeps a "clean" copy in `/usr/share/conky-gruvbox-dark`; the widgets
run from the copy in `~/.config/conky/gruvbox-dark` (edit this one if you wanna customise). 
At each login, `conky-gruvbox-dark start` brings that copy up to date with the package:
files you haven't changed are updated, files you have are kept, with the new version
written beside them as `.pacnew`. `conky-gruvbox-dark uninstall` stops the widgets
and deletes the login entry

Under Wayland, `conky-gruvbox-dark start` runs `wayland/start.sh` instead of `start.sh`,
so the same login entry works in both sessions. Wayland needs conky 1.25.4 or newer and
Wayfire's `layer-output` plugin; `wayland/README.md` has the details.

## Installing on Alpine

Needs Alpine edge (or 3.25 once it's out): 3.24 ships conky 1.24.

```sh
doas apk add alpine-sdk
doas addgroup $USER abuild  # then log out and back in
abuild-keygen -a -i         # once: the key abuild signs packages with
cd alpine && abuild -r -P ~/packages
doas apk add --repository ~/packages/conkyconf conky-gruvbox-dark
conky-gruvbox-dark install  # as your user, same as on Arch
```

abuild names the repo after the folder `alpine/` is in: `conkyconf` for a plain
clone, so adjust the `apk add` path if you cloned it under another name. `-P` fixes
where the repo goes, since the default differs between Alpine releases.
On 3.24, `abuild -r` stops with `conky-1.24.0-r0 breaks ... conky>=1.25`.

The APKBUILD builds a pinned commit, not the checkout it sits in: to package a
newer one, set `_commit` and `pkgver` (`0_git<commit date>`), then run `abuild checksum`.
Alpine has no optional dependencies, so the install message lists the extras
(picom, upower, geoclue, ...). Maple Mono NF CN isn't packaged on Alpine: put its
`.ttf` files in `~/.local/share/fonts`.

## Notes

- Corsair wireless peripheral batteries are read automatically from a running
  [OpenLinkHub](https://github.com/jurkovic-nikola/OpenLinkHub) service at
  `http://127.0.0.1:27003/api/batteryStats`. This includes the HS80 MAX WIRELESS,
  plus mice, keyboards and controllers supported by OpenLinkHub. No extra Python
  packages or device permissions are needed. The card refreshes every 15 seconds,
  shows charging/full status when supplied, and omits disconnected devices.
  Older OpenLinkHub versions without connection/charging fields show the level
  only; upgrade OpenLinkHub for reliable disconnect detection.
  If its address/port differs, set `OPENLINKHUB_URL` (the base URL, without `/api`)
  in the environment used to launch Conky. An unavailable service leaves the other
  battery sources working; matching UPower entries are replaced to avoid duplicates.
- ~~Battery percentage for AirPods is read via the AAP L2CAP protocol (PSM
  0x1001), falling back to the encrypted BLE advertisement when a nearby
  iPhone has stolen that session.~~ Now pulls data from [podctl](https://github.com/Rockykln/podctl).
- Weather data comes from the Australian Government's Bureau of Meteorology's public `/fwo/` products.
  Observations update every 30 minutes and the forecast a few times a day;
  the widget caches for 15 minutes. Click the refresh icon in the weather
  card's header to fetch immediately (`lua/weather.lua` → `bin/weather.py
  --refresh`): it turns yellow while fetching and red if the fetch failed.
  - The card follows you around. By default it finds its location by IP
    geolocation (ipinfo.io, falling back to ipapi.co), then uses the nearest
    BOM weather station and the nearest town/metro forecast area
    (`bin/weatherloc.py`). The location is re-checked hourly, at once when
    you join a different network, and whenever you click refresh.
  - Outside Australia, or more than 50 km from a BOM station, the whole card
    comes from Open-Meteo instead.
  - Settings live in `weather.conf` (in `~/.config/conky/gruvbox-dark/`); an
    environment variable of the same name wins over it.
  - `WEATHER_GEOLOCATION` picks how the location is found: `ip` (default) or
    `geoclue`. IP geolocation can be coarse (often the state capital) and a
    VPN moves it to the VPN's exit point. GeoClue goes by the Wi-Fi networks
    in range instead, so a VPN does not move it, but it is only as good as
    GeoClue's Wi-Fi database (beaconDB by default); where that knows none of
    the networks, GeoClue falls back to the IP address too. GeoClue mode needs
    `geoclue` and `python-gobject`; the package installs
    `/etc/geoclue/conf.d/90-conky-gruvbox-dark.conf` to allow the card, and
    on desktops without a GeoClue agent (XFCE, most window managers) the card
    starts GeoClue's demo agent only for the few seconds of each lookup.
  - The card is labelled with the suburb you are in (OpenStreetMap
    Nominatim, from coordinates rounded to ~100 m, cached per place), not
    the BOM station it reads from; an IP location gets the city only.
  - `WEATHER_FORECAST` picks the forecast: `precis` (default) uses BOM's
    public products, whose finest level is the precis area (Perth and about
    a dozen metro suburbs). `bom-api` uses the API behind BOM's website for
    your own suburb's forecast; BOM's terms on that API say "You must not
    use, copy or share it", so it is off unless you turn it on. It falls back
    to `precis` if the API fails.
  - To pin a spot, set `WEATHER_LOCATION=-31.95,115.86` in `weather.conf`.
    To pin a BOM station the way it worked before, set `WEATHER_WMO` (see the
    docstring in `bin/weather.py`).
- Fuel prices come from FuelWatch WA's public RSS feed: the
  statewide average across every reporting site, then the five cheapest in
  Perth metro (FuelWatch regions 25/26/27; `FUEL_REGIONS` to change).
  WA prices change once a day at 06:00; the date in the header turns red if
  the cached prices are not today's.
  Click the fuel label in the card's header to cycle ULP 91 → PULP 95 →
  PULP 98 → diesel → brand diesel → LPG → E85 (right-click goes back).
- `bin/reflow.py` re-reads the monitor head origin on every pass so a monitor
  hotplug doesn't strand the widget stack off-screen.
- Updated to target the window positioning changes introduced in Conky 1.25. YMMV for older versions
