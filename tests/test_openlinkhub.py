"""Run with python3 -m unittest discover -s tests."""

import json
import os
from pathlib import Path
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import batteries
import openlinkhub


def row(**changes):
    return {"Device": "HS80 MAX WIRELESS", "Level": 83, "DeviceType": 2,
            "Charging": 2, "Connected": True, **changes}


def payload(**rows):
    return {"code": 200, "status": 1, "data": rows}


class BatteryParsing(unittest.TestCase):
    def test_device_types_and_charge_states(self):
        for device_type, kind in ((0, 6), (1, 5), (2, 17), (3, 12), (99, 0)):
            for charge in range(4):
                with self.subTest(device_type=device_type, charge=charge):
                    result, = openlinkhub.parse(payload(a=row(
                        DeviceType=device_type, Charging=charge)))
                    self.assertEqual(result["kind"], kind)
                    self.assertEqual(result["charging"], charge in (1, 3))
                    self.assertEqual(result["full"], charge == 3)

    def test_legacy_api_without_optional_fields(self):
        result, = openlinkhub.parse(payload(a={
            "Device": "HS80 MAX WIRELESS", "Level": 62, "DeviceType": 2}))
        self.assertEqual(result["pct"], 62)
        self.assertFalse(result["charging"])

    def test_zero_and_full_are_valid(self):
        readings = openlinkhub.parse(payload(a=row(Level=0), b=row(Level=100)))
        self.assertEqual([r["pct"] for r in readings], [0, 100])

    def test_invalid_rows_do_not_hide_valid_device(self):
        invalid = [None, [], row(Connected=False), row(Connected="false"),
                   row(Device=""), row(Device=None), row(Level=None),
                   row(Level="83"), row(Level=True), row(Level=-1),
                   row(Level=101), row(Level=float("nan")),
                   row(Level=float("inf"))]
        rows = {str(i): r for i, r in enumerate(invalid)}
        rows["good"] = row()
        result, = openlinkhub.parse(payload(**rows))
        self.assertEqual(result["serial"], "good")

    def test_invalid_responses(self):
        for response in (None, [], {}, {"status": 0, "data": {}},
                         {"status": 1, "data": []}):
            self.assertEqual(openlinkhub.parse(response), [])


class BatteryMerge(unittest.TestCase):
    def merge(self, devices, rows=None):
        found = openlinkhub.parse(payload(a=row()) if rows is None else rows)
        with patch.object(openlinkhub, "read", return_value=found):
            return batteries.add_openlinkhub(devices)

    def test_model_duplicate_is_replaced(self):
        devices = [{"_model": "CORSAIR  HS80 MAX WIRELESS", "pct": 55},
                   {"_model": "Other headphones", "pct": 45}]
        result = self.merge(devices)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["pct"], 45)
        self.assertEqual(result[1]["pct"], 83)
        self.assertEqual(result[1]["glyph"], batteries.GLYPH[17])
        self.assertFalse(result[1]["coarse"])

    def test_serial_takes_precedence_over_model(self):
        result = self.merge([
            {"_model": "Different label", "_serial": "A"},
            {"_model": "HS80 MAX WIRELESS", "_serial": "different"},
            {"name": "AirPods", "pct": 20}])
        self.assertEqual(len(result), 3)
        self.assertEqual(result[0]["_serial"], "different")
        self.assertEqual(result[1]["name"], "AirPods")

    def test_unavailable_service_preserves_upower(self):
        devices = [{"_model": "HS80 MAX WIRELESS", "pct": 55}]
        self.assertEqual(self.merge(devices, payload()), devices)
        with patch.object(openlinkhub, "read", side_effect=OSError):
            self.assertEqual(batteries.add_openlinkhub(devices), devices)

    def test_collect_sorts_and_removes_internal_metadata(self):
        props = {"Type": 5, "IsPresent": True, "Model": "Mouse",
                 "Percentage": 70, "Serial": "mouse"}
        with patch.object(batteries, "enumerate_paths", return_value=["/mouse"]), \
                patch.object(batteries, "prop_call", return_value=props), \
                patch.object(batteries, "swap_in_airpods", side_effect=lambda d: d), \
                patch.object(batteries, "add_idevices", side_effect=lambda d: d), \
                patch.object(openlinkhub, "read", return_value=openlinkhub.parse(
                    payload(a=row()))):
            result = batteries.collect()
        self.assertEqual([d["name"] for d in result], ["Mouse", "HS80 MAX WIRELESS"])
        self.assertTrue(all(not k.startswith("_") and k != "order"
                            for d in result for k in d))


class BatteryHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                cls.path = self.path
                self.send_response(cls.status)
                self.end_headers()
                self.wfile.write(cls.body)

            def log_message(self, *args):
                pass

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = "http://127.0.0.1:%d/" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        type(self).status = 200
        type(self).body = json.dumps(payload(a=row())).encode()
        self.env = patch.dict(os.environ, {"OPENLINKHUB_URL": self.url,
                                          "http_proxy": "http://127.0.0.1:1"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_real_http_request_ignores_proxy(self):
        result, = openlinkhub.read()
        self.assertEqual(result["pct"], 83)
        self.assertEqual(type(self).path, "/api/batteryStats")

    def test_http_error_and_invalid_json(self):
        type(self).status = 503
        self.assertEqual(openlinkhub.read(), [])
        type(self).status = 200
        type(self).body = b"not json"
        self.assertEqual(openlinkhub.read(), [])

    def test_response_limit(self):
        with patch.object(openlinkhub, "MAX_BYTES", 10):
            self.assertEqual(openlinkhub.read(), [])

    def test_timeout(self):
        with patch.object(openlinkhub.urllib.request.OpenerDirector, "open",
                          side_effect=TimeoutError) as request:
            self.assertEqual(openlinkhub.read(), [])
            self.assertEqual(request.call_args.kwargs["timeout"], openlinkhub.TIMEOUT)


if __name__ == "__main__":
    unittest.main()
