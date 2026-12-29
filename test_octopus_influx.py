import json
import unittest
import unittest.mock
import urllib.parse
from datetime import datetime, timedelta, timezone

import octopus_influx as oi

UTC = timezone.utc
START = datetime(2026, 1, 9, tzinfo=UTC)

ACCOUNT = {"properties": [{"moved_out_at": None, "electricity_meter_points": [
    {"mpan": "1000", "is_export": False, "meters": [{"serial_number": "E1"}], "agreements": [
        {"tariff_code": "E-1R-AGILE-24-10-01-C", "valid_from": "2025-01-01T00:00:00Z", "valid_to": "2026-01-09T12:00:00Z"},
        {"tariff_code": "E-2R-VAR-22-11-01-C", "valid_from": "2026-01-09T12:00:00Z", "valid_to": None}]},
    {"mpan": "2000", "is_export": True, "meters": [{"serial_number": "E1"}], "agreements": [
        {"tariff_code": "E-1R-OUTGOING-FIX-12M-19-05-13-C", "valid_from": "2025-01-01T00:00:00Z", "valid_to": None}]}],
    "gas_meter_points": [{"mprn": "3000", "meters": [{"serial_number": "G1"}], "agreements": [
        {"tariff_code": "G-1R-VAR-22-11-01-C", "valid_from": "2025-01-01T00:00:00Z", "valid_to": None}]}]}]}


def half_hours(hours):
    return [{"interval_start": (START + timedelta(minutes=30 * i)).isoformat(), "consumption": 0.5}
            for i in range(hours * 2)]


class FakeApi:
    def __init__(self):
        self.agile = [{"value_inc_vat": 10.0 + i, "valid_from": oi.iso(START + timedelta(minutes=30 * i)),
                       "valid_to": oi.iso(START + timedelta(minutes=30 * (i + 1))), "payment_method": None}
                      for i in range(48)]

    def __call__(self, url, headers=None, **_):
        path = urllib.parse.urlparse(url).path.removeprefix("/v1")
        flat = lambda v: [{"value_inc_vat": v, "valid_from": "2024-01-01T00:00:00Z", "valid_to": None,
                           "payment_method": "DIRECT_DEBIT"},
                          {"value_inc_vat": v + 99, "valid_from": "2024-01-01T00:00:00Z", "valid_to": None,
                           "payment_method": "NON_DIRECT_DEBIT"}]
        results = {
            "/accounts/A-1/": None,
            "/electricity-meter-points/1000/meters/E1/consumption/": half_hours(24),
            "/electricity-meter-points/2000/meters/E1/consumption/": half_hours(1),
            "/gas-meter-points/3000/meters/G1/consumption/": half_hours(1),
            "/products/AGILE-24-10-01/electricity-tariffs/E-1R-AGILE-24-10-01-C/standard-unit-rates/": self.agile,
            "/products/AGILE-24-10-01/electricity-tariffs/E-1R-AGILE-24-10-01-C/standing-charges/": flat(50.0),
            "/products/VAR-22-11-01/electricity-tariffs/E-2R-VAR-22-11-01-C/day-unit-rates/": flat(30.0),
            "/products/VAR-22-11-01/electricity-tariffs/E-2R-VAR-22-11-01-C/night-unit-rates/": flat(8.0),
            "/products/VAR-22-11-01/electricity-tariffs/E-2R-VAR-22-11-01-C/standing-charges/": flat(60.0),
            "/products/OUTGOING-FIX-12M-19-05-13/electricity-tariffs/E-1R-OUTGOING-FIX-12M-19-05-13-C/standard-unit-rates/": flat(15.0),
            "/products/VAR-22-11-01/gas-tariffs/G-1R-VAR-22-11-01-C/standard-unit-rates/": flat(6.0),
            "/products/VAR-22-11-01/gas-tariffs/G-1R-VAR-22-11-01-C/standing-charges/": flat(30.0),
        }
        if path == "/accounts/A-1/":
            return json.dumps(ACCOUNT).encode()
        if path not in results:
            raise RuntimeError(f"HTTP 404 from {path}")
        return json.dumps({"results": results[path], "next": None}).encode()


class Capture:
    def __init__(self):
        self.lines = []

    def write(self, points):
        self.lines += points

    def find(self, measurement, **tags):
        out = []
        for row in self.lines:
            head, fields, ts = row.split(" ")
            parts = head.split(",")
            if parts[0] == measurement and all(f"{k}={v}" in parts for k, v in tags.items()):
                out.append((dict(f.split("=") for f in fields.split(",")), int(ts)))
        return out


def config(**overrides):
    base = {"gas_units": "m3", "gas_volume_correction": 1.02264, "gas_calorific_value": 39.5,
            "economy7": oi.Economy7Window.parse("00:30-07:30")}
    return base | overrides


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.octopus = oi.Octopus("key", fetch=FakeApi())
        self.meters = oi.discover_meters(self.octopus, "A-1")
        self.out = Capture()
        self.failures = oi.Collector(self.octopus, self.out, config()).run_once(
            self.meters, START, START + timedelta(days=1))

    def test_discovers_import_export_and_gas(self):
        self.assertEqual([(m.fuel, m.point_id, m.direction) for m in self.meters],
                         [("electricity", "1000", "import"), ("electricity", "2000", "export"), ("gas", "3000", "import")])

    def test_agile_cost_uses_half_hourly_rate_then_switches_to_economy7(self):
        rows = {ts: f for f, ts in self.out.find("electricity_consumption", mpan="1000")}
        ts = lambda h, m=0: int((START + timedelta(hours=h, minutes=m)).timestamp())
        self.assertEqual(float(rows[ts(1, 30)]["unit_rate"]), 13.0)  # 4th Agile slot
        self.assertAlmostEqual(float(rows[ts(1, 30)]["cost"]), 0.5 * 13.0 / 100)
        self.assertAlmostEqual(float(rows[ts(1, 30)]["total_cost"]), 0.5 * 13.0 / 100 + 0.5 / 48)
        self.assertEqual(float(rows[ts(12)]["unit_rate"]), 30.0)  # E7 day after tariff change
        self.assertEqual(len(rows), 48)
        tariffs = {r.split(",tariff_code=")[1].split(",")[0].split(" ")[0]
                   for r in self.out.lines if r.startswith("electricity_consumption") and "mpan=1000" in r}
        self.assertEqual(tariffs, {"E-1R-AGILE-24-10-01-C", "E-2R-VAR-22-11-01-C"})

    def test_economy7_night_window(self):
        e7 = oi.Economy7Window.parse("00:30-07:30")
        self.assertTrue(e7.is_night(datetime(2026, 1, 10, 0, 30, tzinfo=UTC)))
        self.assertFalse(e7.is_night(datetime(2026, 1, 10, 7, 30, tzinfo=UTC)))
        wrap = oi.Economy7Window.parse("23:00-06:00")
        self.assertTrue(wrap.is_night(datetime(2026, 1, 10, 23, 30, tzinfo=UTC)))
        self.assertFalse(wrap.is_night(datetime(2026, 1, 10, 12, tzinfo=UTC)))

    def test_direct_debit_price_preferred(self):
        export = self.out.find("electricity_consumption", mpan="2000", direction="export")
        self.assertEqual({float(f["unit_rate"]) for f, _ in export}, {15.0})

    def test_gas_m3_converted_to_kwh(self):
        gas = self.out.find("gas_consumption", mprn="3000")
        self.assertEqual(len(gas), 2)
        kwh = 0.5 * 1.02264 * 39.5 / 3.6
        self.assertAlmostEqual(float(gas[0][0]["consumption_kwh"]), kwh)
        self.assertAlmostEqual(float(gas[0][0]["cost"]), kwh * 6.0 / 100)

    def test_standing_charges_and_unit_rates_written(self):
        self.assertEqual(float(self.out.find("electricity_standing_charges", mpan="1000")[0][0]["cost"]), 0.5)
        self.assertEqual(len(self.out.find("electricity_unit_rates", mpan="1000", rate_type="standard")), 24)
        # Missing export standing charge (404) is tolerated rather than failing the meter.
        self.assertEqual(self.failures, 0)

    def test_line_protocol_escaping(self):
        self.assertEqual(oi.line("m", {"a": "x y,z=1", "empty": ""}, {"v": 1.5, "n": 3}, START),
                         f"m,a=x\\ y\\,z\\=1 v=1.5,n=3i {int(START.timestamp())}")


class AccountRatesTest(unittest.TestCase):
    def test_unpublished_tariff_banded_by_local_offpeak_window(self):
        class Gql:
            def graphql(self, query, variables):
                rates = [{"validFrom": "2026-10-16T00:00:00+01:00", "validTo": None, "value": v} for v in (5.6, 37.3)]
                return {"account": {"gasAgreements": [], "electricityAgreements": [
                    {"tariff": {"tariffCode": "E-1R-IOG-SMB-X-D", "unitRates": rates}}]}}
        collector = oi.Collector(Gql(), None, config(account="A-1", offpeak_window=oi.LocalWindow.parse("23:30-05:30")))
        agreement = oi.Agreement("E-1R-IOG-SMB-X-D", datetime(2026, 7, 19, 23, tzinfo=UTC), None)
        with self.assertLogs("octopus-influx", "WARNING"):
            table = oi.RateTable(collector.account_rates(agreement, datetime(2026, 10, 14, tzinfo=UTC),
                                                         datetime(2026, 12, 31, tzinfo=UTC)))
        at = lambda *args: table.at(datetime(*args, tzinfo=UTC))
        self.assertIsNone(at(2026, 10, 15, 12))  # before the known rates
        self.assertEqual(at(2026, 10, 16, 22, 30), 5.6)  # 23:30 BST
        self.assertEqual(at(2026, 10, 17, 5, 0), 37.3)  # 06:00 BST
        self.assertEqual(at(2026, 12, 23, 23, 0), 37.3)  # 23:00 GMT
        self.assertEqual(at(2026, 12, 24, 5, 0), 5.6)  # 05:00 GMT
        self.assertEqual(at(2026, 12, 24, 5, 30), 37.3)


class IntelligentTest(unittest.TestCase):
    def test_iog_smb_uses_intelli_prices_and_reprices_smart_charge_slots(self):
        intelli = "/products/INTELLI-VAR-X/electricity-tariffs/E-1R-INTELLI-VAR-X-D/"
        bands = [(START - timedelta(hours=0.5), START + timedelta(hours=5.5), 5.6),
                 (START + timedelta(hours=5.5), START + timedelta(hours=23.5), 37.3)]
        responses = {
            intelli + "standard-unit-rates/": [{"value_inc_vat": v, "valid_from": oi.iso(a), "valid_to": oi.iso(b)}
                                               for a, b, v in bands],
            intelli + "standing-charges/": [{"value_inc_vat": 66.0, "valid_from": "2026-01-01T00:00:00Z", "valid_to": None}],
            "/electricity-meter-points/1/meters/S/consumption/": [
                {"interval_start": oi.iso(START + timedelta(hours=h)), "consumption": kwh}
                for h, kwh in ((1, 3.8), (6, 3.8), (6.5, 0.3), (7, 1.6))],
        }

        def fetch(url, **_):
            path = urllib.parse.urlparse(url).path.removeprefix("/v1")
            return json.dumps({"results": responses.get(path, []), "next": None}).encode()

        meter = oi.Meter("electricity", "1", "S", "import",
                         [oi.Agreement("E-1R-IOG-SMB-VAR-X-D", START - timedelta(days=30), None)])
        out = Capture()
        oi.Collector(oi.Octopus("k", fetch=fetch), out, config(smart_charge_threshold=1.5)).collect_meter(
            meter, START, START + timedelta(days=1))
        rows = {datetime.fromtimestamp(ts, UTC).hour + datetime.fromtimestamp(ts, UTC).minute / 60: f
                for f, ts in out.find("electricity_consumption")}
        self.assertEqual(float(rows[1]["unit_rate"]), 5.6)  # normal off-peak window
        self.assertNotIn("smart_charge", rows[1])
        self.assertEqual(float(rows[6]["unit_rate"]), 5.6)  # EV charging in peak -> smart charge
        self.assertEqual(rows[6]["smart_charge"], "1i")
        self.assertEqual(float(rows[6.5]["unit_rate"]), 37.3)  # ordinary household load stays peak
        self.assertEqual(float(rows[7]["unit_rate"]), 5.6)
        self.assertAlmostEqual(float(rows[6.5]["standing_charge_cost"]), 0.66 / 48)
        # EV split: baseline is the median non-EV half-hour (0.3 kWh).
        self.assertAlmostEqual(float(rows[6]["ev_kwh"]), 3.5)
        self.assertAlmostEqual(float(rows[6]["home_kwh"]), 0.3)
        self.assertAlmostEqual(float(rows[6]["ev_cost"]), 3.5 * 5.6 / 100)
        self.assertEqual(float(rows[6.5]["ev_kwh"]), 0.0)
        self.assertAlmostEqual(float(rows[6.5]["home_cost"]), 0.3 * 37.3 / 100)

    def test_ev_sessions_written(self):
        class Gql:
            def graphql(self, query, variables):
                return {"devices": [{"id": "d1", "name": "Zappi", "chargingSessions": {"edges": [{"node": {
                    "start": "2026-12-27T19:13:00Z", "end": "2026-12-28T08:00:00Z",
                    "energyAdded": {"value": "43.72"}, "type": "SMART"}}]}}, {"id": "d2", "name": "Other"}]}
        out = Capture()
        oi.Collector(Gql(), out, config(account="A-1")).collect_ev_sessions()
        [(fields, ts)] = out.find("ev_charging_sessions", device_id="d1")
        self.assertEqual(float(fields["energy_added_kwh"]), 43.72)
        self.assertAlmostEqual(float(fields["duration_hours"]), 12.783333333333333)


class ConfigTest(unittest.TestCase):
    def test_blank_and_whitespace_values_fall_back_to_defaults(self):
        env = {"OCTOPUS_API_KEY": "k", "OCTOPUS_ACCOUNT_NUMBER": "A-1", "INFLUX_URL": " http://h:8086 ",
               "BACKFILL_FROM": " ", "LOOKBACK_DAYS": " ", "INFLUX_USERNAME": ""}
        with unittest.mock.patch.dict(oi.os.environ, env, clear=True):
            cfg = oi.load_config()
        self.assertIsNone(cfg["backfill_from"])
        self.assertEqual(cfg["lookback_days"], 7)
        self.assertEqual(cfg["influx"]["url"], "http://h:8086")
        self.assertIsNone(cfg["influx"]["username"])


class InfluxWriterTest(unittest.TestCase):
    def test_v1_and_v2_urls(self):
        calls = []
        v1 = oi.InfluxWriter({"url": "http://h:8086/", "version": "1", "database": "telegraf",
                              "retention_policy": "autogen", "username": "u", "password": "p"},
                             fetch=lambda url, **kw: calls.append((url, kw)))
        v1.write(["a", "b"])
        self.assertEqual(calls[0][0], "http://h:8086/write?db=telegraf&precision=s&rp=autogen")
        self.assertEqual(calls[0][1]["data"], b"a\nb")
        self.assertTrue(calls[0][1]["headers"]["Authorization"].startswith("Basic "))
        v2 = oi.InfluxWriter({"url": "http://h:8086", "version": "2", "org": "o", "bucket": "b", "token": "t"},
                             fetch=lambda url, **kw: calls.append((url, kw)))
        v2.write(["a"])
        self.assertEqual(calls[1][0], "http://h:8086/api/v2/write?org=o&bucket=b&precision=s")
        self.assertEqual(calls[1][1]["headers"]["Authorization"], "Token t")


if __name__ == "__main__":
    unittest.main()
