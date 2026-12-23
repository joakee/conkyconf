#!/usr/bin/env python3
"""Wireless peripheral batteries from OpenLinkHub's read-only HTTP API.

OpenLinkHub already owns and polls the USB receivers; asking its batteryStats
endpoint avoids competing for HID access or needing elevated permissions.
No persistent cache: disconnected devices and unavailable services must not
leave old percentages on the card. Older releases omit Connected and Charging;
their battery readings still work, without a charging badge.

API: https://github.com/jurkovic-nikola/OpenLinkHub/blob/main/api/README.md
Types/charging: src/stats/stats.go; device types: src/battery/battery.go.
"""

import http.client
import json
import os
import urllib.error
import urllib.request

URL = "http://127.0.0.1:27003"
TIMEOUT = 1
MAX_BYTES = 1024 * 1024
# OpenLinkHub DeviceType -> UPower DeviceKind (for the existing icons/order).
KINDS = {0: 6, 1: 5, 2: 17, 3: 12}


def parse(payload):
    """Validate each row independently so one bad peripheral cannot hide others."""
    if not isinstance(payload, dict) or payload.get("status") != 1:
        return []
    data = payload.get("data")
    if not isinstance(data, dict):
        return []

    out = []
    for serial, device in data.items():
        if not isinstance(device, dict):
            continue
        if "Connected" in device and device["Connected"] is not True:
            continue
        model, pct = device.get("Device"), device.get("Level")
        if not isinstance(model, str) or not model.strip():
            continue
        if type(pct) not in (int, float) or not 0 <= pct <= 100:
            continue
        device_type = device.get("DeviceType")
        kind = KINDS.get(device_type, 0) if type(device_type) is int else 0
        charge = device.get("Charging")
        charge = charge if type(charge) is int else 0
        out.append({
            "model": model.strip(),
            "serial": serial,
            "kind": kind,
            "pct": round(pct),
            "charging": charge in (1, 3),
            "full": charge == 3,
        })
    return out


def read():
    """Return current readings, or nothing if the optional service is unavailable."""
    url = os.environ.get("OPENLINKHUB_URL", URL).rstrip("/")
    # Do not send local peripheral requests through an environment HTTP proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url + "/api/batteryStats", timeout=TIMEOUT) as response:
            body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            return []
        return parse(json.loads(body))
    except urllib.error.HTTPError as error:
        error.close()
        return []
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
        return []
