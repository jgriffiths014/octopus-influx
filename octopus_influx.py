"""Collect Octopus Energy consumption, rates and costs into an existing InfluxDB (1.x or 2.x)."""
import base64
import bisect
import json
import logging
import os
import signal
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

API = os.environ.get("OCTOPUS_API_URL", "https://api.octopus.energy/v1")
UTC = timezone.utc
log = logging.getLogger("octopus-influx")


def env(name, default=None, required=False):
    # Unraid passes blank template fields as a single space, so whitespace-only counts as unset.
    value = (os.environ.get(name) or "").strip() or default
    if required and not value:
        sys.exit(f"Missing required environment variable {name}")
    return value


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC) if value else None


def iso(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def http(url, *, data=None, headers=None, method=None, retries=3):
    for attempt in range(retries):
        request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            body = error.read().decode(errors="replace")[:500]
            if (error.code < 500 and error.code != 429) or attempt == retries - 1:
                raise RuntimeError(f"HTTP {error.code} from {url.split('?')[0]}: {body}") from None
        except urllib.error.URLError as error:
            if attempt == retries - 1:
                raise RuntimeError(f"Cannot reach {url.split('?')[0]}: {error.reason}") from None
        time.sleep(5 * (attempt + 1))


ACCOUNT_TARIFFS_QUERY = """query($account: String!) { account(accountNumber: $account) {
  electricityAgreements { validFrom validTo tariff { ...rates } }
  gasAgreements { validFrom validTo tariff { ...rates } } } }
fragment rates on TariffType {
  ... on StandardTariff { tariffCode unitRate }
  ... on HalfHourlyTariff { tariffCode unitRates { validFrom validTo value } }
}"""


EV_DEVICES_QUERY = """query($account: String!) { devices(accountNumber: $account) { id name
  ... on SmartFlexChargePoint { chargingSessions(first: 100) { edges { node { start end energyAdded { value } ...t } } } }
  ... on SmartFlexVehicle { chargingSessions(first: 100) { edges { node { start end energyAdded { value } ...t } } } } } }
fragment t on SmartFlexChargingSession { type }"""


class Octopus:
    def __init__(self, api_key, fetch=http):
        self.api_key = api_key
        self.auth = {"Authorization": "Basic " + base64.b64encode(f"{api_key}:".encode()).decode()}
        self.fetch = fetch

    def graphql(self, query, variables=None):
        def call(body, headers):
            data = json.dumps(body).encode()
            response = json.loads(self.fetch(f"{API}/graphql/", data=data, method="POST",
                                             headers={"Content-Type": "application/json", **headers}))
            if response.get("errors"):
                raise RuntimeError(f"GraphQL error: {response['errors'][0].get('message')}")
            return response["data"]
        token = call({"query": "mutation($k: String!) { obtainKrakenToken(input: {APIKey: $k}) { token } }",
                      "variables": {"k": self.api_key}}, {})["obtainKrakenToken"]["token"]
        return call({"query": query, "variables": variables or {}}, {"Authorization": token})

    def get(self, path, **params):
        url = f"{API}{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
        return json.loads(self.fetch(url, headers=self.auth))

    def paged(self, path, **params):
        url = f"{API}{path}?" + urllib.parse.urlencode(params)
        while url:
            page = json.loads(self.fetch(url, headers=self.auth))
            yield from page.get("results", [])
            url = page.get("next")


def product_code(tariff_code):
    # E-1R-AGILE-24-10-01-C -> AGILE-24-10-01
    return "-".join(tariff_code.split("-")[2:-1])


def proxy_tariff(tariff_code):
    """Public tariff with identical pricing for tariffs whose own prices aren't published."""
    if "-IOG-SMB-" in tariff_code:
        return tariff_code.replace("-IOG-SMB-", "-INTELLI-")
    return None


def is_intelligent(tariff_code):
    return "-INTELLI-" in tariff_code or "-IOG-" in tariff_code


@dataclass
class Agreement:
    tariff_code: str
    valid_from: datetime
    valid_to: datetime | None

    def overlaps(self, start, end):
        return self.valid_from < end and (self.valid_to is None or self.valid_to > start)

    def covers(self, when):
        return self.valid_from <= when and (self.valid_to is None or when < self.valid_to)


@dataclass
class Meter:
    fuel: str  # electricity | gas
    point_id: str  # MPAN or MPRN
    serial: str
    direction: str  # import | export
    agreements: list = field(default_factory=list)

    @property
    def consumption_path(self):
        kind = "electricity-meter-points" if self.fuel == "electricity" else "gas-meter-points"
        return f"/{kind}/{self.point_id}/meters/{self.serial}/consumption/"

    def tariff_at(self, when):
        return next((a.tariff_code for a in self.agreements if a.covers(when)), "unknown")


def discover_meters(octopus, account):
    data = octopus.get(f"/accounts/{account}/")
    meters = []
    for prop in data.get("properties", []):
        if prop.get("moved_out_at"):
            continue
        for fuel, key, id_key in (("electricity", "electricity_meter_points", "mpan"),
                                  ("gas", "gas_meter_points", "mprn")):
            for point in prop.get(key, []):
                agreements = [Agreement(a["tariff_code"], parse_time(a["valid_from"]), parse_time(a.get("valid_to")))
                              for a in point.get("agreements", [])]
                direction = "export" if point.get("is_export") else "import"
                for m in point.get("meters", []):
                    if m.get("serial_number"):
                        meters.append(Meter(fuel, point[id_key], m["serial_number"], direction, agreements))
    return meters


class RateTable:
    """Time-banded price lookup (valid_from inclusive, valid_to exclusive, None = open-ended)."""

    def __init__(self, rows):
        self.rows = sorted(rows, key=lambda r: r[0])
        self.starts = [r[0] for r in self.rows]

    def at(self, when):
        i = bisect.bisect_right(self.starts, when) - 1
        if i >= 0:
            start, end, value, _ = self.rows[i]
            if end is None or when < end:
                return value
        return None


@dataclass
class Economy7Window:
    start: int  # minutes after midnight UTC (E7 meter clocks run on GMT all year)
    end: int

    @classmethod
    def parse(cls, text):
        to_min = lambda s: int(s.split(":")[0]) * 60 + int(s.split(":")[1])
        a, b = text.split("-")
        return cls(to_min(a), to_min(b))

    def is_night(self, when):
        minute = when.hour * 60 + when.minute
        if self.start < self.end:
            return self.start <= minute < self.end
        return minute >= self.start or minute < self.end


class LocalWindow(Economy7Window):
    """Off-peak window in local clock time (e.g. Intelligent Octopus Go 23:30-05:30 Europe/London)."""

    def __init__(self, start, end, tz):
        super().__init__(start, end)
        self.tz = tz

    @classmethod
    def parse(cls, text, tz_name="Europe/London"):
        window = Economy7Window.parse(text)
        return cls(window.start, window.end, ZoneInfo(tz_name))

    def is_night(self, when):
        return super().is_night(when.astimezone(self.tz))


def banded_rows(start, end, peak, off_peak, window):
    """Half-hourly peak/off-peak bands between start and end, merging contiguous slots."""
    rows = []
    slot = start.replace(minute=0 if start.minute < 30 else 30, second=0, microsecond=0)
    while slot < end:
        value = off_peak if window.is_night(slot) else peak
        slot_start, slot_end = max(slot, start), min(slot + timedelta(minutes=30), end)
        if rows and rows[-1][2] == value and rows[-1][1] == slot_start:
            rows[-1] = (rows[-1][0], slot_end, value, None)
        else:
            rows.append((slot_start, slot_end, value, None))
        slot += timedelta(minutes=30)
    return rows


def escape_tag(value):
    return str(value).replace("\\", "\\\\").replace(",", "\\,").replace("=", "\\=").replace(" ", "\\ ")


def line(measurement, tags, fields, when):
    tag_str = "".join(f",{k}={escape_tag(v)}" for k, v in sorted(tags.items()) if v not in (None, ""))
    field_str = ",".join(f"{k}={v}i" if isinstance(v, int) and not isinstance(v, bool) else f"{k}={float(v)!r}"
                         for k, v in fields.items())
    return f"{measurement}{tag_str} {field_str} {int(when.timestamp())}"


class Collector:
    def __init__(self, octopus, writer, config):
        self.octopus = octopus
        self.writer = writer
        self.config = config
        self.account_tariffs = None

    def account_rates(self, agreement, start, end):
        """Fallback for tariffs whose prices aren't published (e.g. IOG-SMB): the account's own rates via GraphQL.

        The account API only lists rate values, not their time bands, so two-value tariffs are split
        into peak/off-peak using OFFPEAK_WINDOW_LOCAL.
        """
        if self.account_tariffs is None:
            data = self.octopus.graphql(ACCOUNT_TARIFFS_QUERY, {"account": self.config["account"]})["account"]
            self.account_tariffs = [a["tariff"] for a in data["electricityAgreements"] + data["gasAgreements"]
                                    if a.get("tariff")]
        rates = []
        for tariff in self.account_tariffs:
            if tariff.get("tariffCode") != agreement.tariff_code:
                continue
            if tariff.get("unitRate") is not None:
                rates.append((None, None, float(tariff["unitRate"])))
            for r in tariff.get("unitRates") or []:
                rates.append((parse_time(r["validFrom"]), parse_time(r["validTo"]), float(r["value"])))
        lo = max(start, agreement.valid_from)
        hi = min(end, agreement.valid_to) if agreement.valid_to else end
        if any(vt for _, vt, _ in rates):  # properly time-banded already
            return [(max(vf or lo, lo), min(vt or hi, hi), value, None) for vf, vt, value in rates
                    if (vf or lo) < hi and (vt or hi) > lo]
        rows = []
        starts = sorted({vf or agreement.valid_from for vf, _, _ in rates})
        for i, period_start in enumerate(starts):
            values = {value for vf, _, value in rates if (vf or agreement.valid_from) == period_start}
            p_lo, p_hi = max(period_start, lo), min(starts[i + 1], hi) if i + 1 < len(starts) else hi
            if p_lo >= p_hi:
                continue
            if len(values) == 1:
                rows.append((p_lo, p_hi, values.pop(), None))
            else:
                rows += banded_rows(p_lo, p_hi, max(values), min(values), self.config["offpeak_window"])
        if rows and starts[0] > lo:
            log.warning("%s: account rates only known from %s; earlier usage is unpriced",
                        agreement.tariff_code, starts[0].date())
        return rows

    def fetch_rates(self, meter, agreement, kind, start, end, tariff_code=None):
        tariff_code = tariff_code or agreement.tariff_code
        fuel_path = "electricity-tariffs" if meter.fuel == "electricity" else "gas-tariffs"
        path = f"/products/{product_code(tariff_code)}/{fuel_path}/{tariff_code}/{kind}/"
        lo = max(start, agreement.valid_from)
        hi = min(end, agreement.valid_to) if agreement.valid_to else end
        rows = []
        for r in self.octopus.paged(path, period_from=iso(lo), period_to=iso(hi), page_size=1500):
            # Clip each price to the agreement so consecutive tariffs never overlap.
            vf = max(parse_time(r.get("valid_from")) or agreement.valid_from, agreement.valid_from)
            vt = parse_time(r.get("valid_to"))
            if agreement.valid_to and (vt is None or vt > agreement.valid_to):
                vt = agreement.valid_to
            if vt is not None and vt <= vf:
                continue
            rows.append((vf, vt, float(r["value_inc_vat"]), r.get("payment_method")))
        return rows

    def build_rate_tables(self, meter, start, end):
        tables = {"standard": [], "day": [], "night": [], "standing": []}
        tariffs = set()
        for agreement in meter.agreements:
            if not agreement.overlaps(start, end):
                continue
            tariffs.add(agreement.tariff_code)
            two_rate = meter.fuel == "electricity" and "-2R-" in agreement.tariff_code
            kinds = [("day", "day-unit-rates"), ("night", "night-unit-rates")] if two_rate \
                else [("standard", "standard-unit-rates")]
            for name, kind in kinds + [("standing", "standing-charges")]:
                try:
                    rows = self.fetch_rates(meter, agreement, kind, start, end)
                    proxy = proxy_tariff(agreement.tariff_code)
                    if not rows and proxy:
                        rows = self.fetch_rates(meter, agreement, kind, start, end, tariff_code=proxy)
                    if not rows and name == "standard":
                        rows = self.account_rates(agreement, start, end)
                    tables[name] += rows
                except RuntimeError as error:
                    log.warning("Could not fetch %s for %s: %s", kind, agreement.tariff_code, error)
        # Direct debit pricing wins where the API returns several payment methods for the same slot.
        for name, rows in tables.items():
            by_start = {}
            for row in rows:
                if row[0] not in by_start or row[3] == "DIRECT_DEBIT":
                    by_start[row[0]] = row
            tables[name] = RateTable(by_start.values())
        return tables, tariffs

    def unit_rate(self, meter, tables, when):
        if meter.fuel == "electricity" and "-2R-" in meter.tariff_at(when):
            return tables["night" if self.config["economy7"].is_night(when) else "day"].at(when)
        return tables["standard"].at(when)

    def smart_charge_rate(self, meter, tables, when, kwh, rate):
        """Off-peak rate for likely Intelligent Octopus smart-charge slots outside the normal window.

        Octopus doesn't expose past dispatches, so a peak half-hour drawing more than
        SMART_CHARGE_THRESHOLD_KWH (i.e. EV charging) is assumed to have been a dispatch,
        which Octopus bills at the off-peak rate for the whole home.
        """
        threshold = self.config.get("smart_charge_threshold", 0)
        if not threshold or kwh <= threshold or meter.direction != "import" \
                or not is_intelligent(meter.tariff_at(when)):
            return None
        nearby = [r[2] for r in tables["standard"].rows
                  if r[0] < when + timedelta(hours=24) and (r[1] is None or r[1] > when - timedelta(hours=24))]
        off_peak = min(nearby, default=rate)
        return off_peak if off_peak < rate else None

    def to_kwh(self, meter, value):
        if meter.fuel == "gas" and self.config["gas_units"] == "m3":
            return value * self.config["gas_volume_correction"] * self.config["gas_calorific_value"] / 3.6
        return value

    def collect_meter(self, meter, start, end):
        tables, tariffs = self.build_rate_tables(meter, start, end)
        id_tag = "mpan" if meter.fuel == "electricity" else "mprn"
        base_tags = {id_tag: meter.point_id, "direction": meter.direction}
        points = []
        readings = [(parse_time(r["interval_start"]), self.to_kwh(meter, float(r["consumption"])), float(r["consumption"]))
                    for r in self.octopus.paged(meter.consumption_path, period_from=iso(start), period_to=iso(end),
                                                page_size=25000, order_by="period")]
        # EV split: half-hours above the threshold are EV charging on top of the usual household load,
        # estimated as the median of the other half-hours (matches Octopus' charging-session totals to ~2%).
        threshold = self.config.get("smart_charge_threshold", 0)
        split_ev = bool(threshold) and meter.fuel == "electricity" and meter.direction == "import"
        household = [kwh for _, kwh, _ in readings if kwh <= threshold]
        baseline = statistics.median(household) if split_ev and household else 0.0
        for when, kwh, raw in readings:
            fields = {"consumption": raw, "consumption_kwh": kwh}
            ev_kwh = max(0.0, kwh - baseline) if split_ev and kwh > threshold else 0.0
            if split_ev:
                fields["ev_kwh"] = ev_kwh
                fields["home_kwh"] = kwh - ev_kwh
            rate = self.unit_rate(meter, tables, when)
            if rate is not None:
                off_peak = self.smart_charge_rate(meter, tables, when, kwh, rate)
                if off_peak is not None:
                    rate = off_peak
                    fields["smart_charge"] = 1
                fields["unit_rate"] = rate
                fields["cost"] = kwh * rate / 100.0
                if split_ev:
                    fields["ev_cost"] = ev_kwh * rate / 100.0
                    fields["home_cost"] = fields["cost"] - fields["ev_cost"]
            standing = tables["standing"].at(when)
            if standing is not None:
                # Half-hourly share of the daily charge, so usage + standing can be summed over any range.
                fields["standing_charge_cost"] = standing / 100.0 / 48
                if "cost" in fields:
                    fields["total_cost"] = fields["cost"] + fields["standing_charge_cost"]
            tags = dict(base_tags, serial=meter.serial, tariff_code=meter.tariff_at(when))
            points.append(line(f"{meter.fuel}_consumption", tags, fields, when))
        intervals = len(readings)

        # One point per half hour (including future Agile/Tracker prices once published), so any
        # time window can be charted without needing fill() from before the window.
        slot = start.replace(minute=0 if start.minute < 30 else 30, second=0, microsecond=0)
        while slot < end:
            value = self.unit_rate(meter, tables, slot)
            if value is not None:
                tariff = meter.tariff_at(slot)
                kind = ("night" if self.config["economy7"].is_night(slot) else "day") \
                    if meter.fuel == "electricity" and "-2R-" in tariff else "standard"
                tags = dict(base_tags, rate_type=kind, tariff_code=tariff)
                points.append(line(f"{meter.fuel}_unit_rates", tags, {"value_inc_vat": value}, slot))
            slot += timedelta(minutes=30)

        day = start.replace(hour=0, minute=0, second=0, microsecond=0)
        while day < end:
            charge = tables["standing"].at(day)
            if charge is not None:
                tags = dict(base_tags, tariff_code=meter.tariff_at(day))
                points.append(line(f"{meter.fuel}_standing_charges", tags,
                                   {"value_inc_vat": charge, "cost": charge / 100.0}, day))
            day += timedelta(days=1)

        self.writer.write(points)
        log.info("%s %s %s (%s) %s..%s: %d intervals, %d points [%s]", meter.fuel, meter.direction,
                 meter.point_id, meter.serial, start.date(), end.date(), intervals, len(points),
                 ", ".join(sorted(tariffs)) or "no tariff")

    def run_once(self, meters, start, end):
        self.account_tariffs = None
        failures = 0
        for meter in meters:
            try:
                self.collect_meter(meter, start, end)
            except Exception as error:  # keep going for the other meters
                failures += 1
                log.error("Failed collecting %s %s: %s", meter.fuel, meter.point_id, error)
        return failures

    def collect_ev_sessions(self):
        """Store Octopus smart-charging sessions; the API only keeps about a month, so history accumulates here."""
        points = []
        for device in self.octopus.graphql(EV_DEVICES_QUERY, {"account": self.config["account"]})["devices"]:
            for edge in (device.get("chargingSessions") or {}).get("edges", []):
                s = edge["node"]
                begin, finish = parse_time(s["start"]), parse_time(s.get("end"))
                fields = {"energy_added_kwh": float((s.get("energyAdded") or {}).get("value") or 0)}
                if finish:
                    fields["duration_hours"] = (finish - begin).total_seconds() / 3600
                tags = {"device_id": device["id"], "device_name": device.get("name"), "type": s.get("type")}
                points.append(line("ev_charging_sessions", tags, fields, begin))
        self.writer.write(points)
        log.info("EV charging sessions: %d", len(points))


class InfluxWriter:
    def __init__(self, cfg, fetch=http):
        self.fetch = fetch
        url = cfg["url"].rstrip("/")
        self.headers = {"Content-Type": "text/plain; charset=utf-8"}
        if cfg["version"] == "2":
            query = {"org": cfg["org"], "bucket": cfg["bucket"], "precision": "s"}
            self.url = f"{url}/api/v2/write?" + urllib.parse.urlencode(query)
            self.headers["Authorization"] = f"Token {cfg['token']}"
        else:
            query = {"db": cfg["database"], "precision": "s"}
            if cfg.get("retention_policy"):
                query["rp"] = cfg["retention_policy"]
            self.url = f"{url}/write?" + urllib.parse.urlencode(query)
            if cfg.get("username"):
                creds = base64.b64encode(f"{cfg['username']}:{cfg.get('password') or ''}".encode()).decode()
                self.headers["Authorization"] = f"Basic {creds}"

    def write(self, points, batch=5000):
        for i in range(0, len(points), batch):
            self.fetch(self.url, data="\n".join(points[i:i + batch]).encode(), headers=self.headers, method="POST")


def load_config():
    version = env("INFLUX_VERSION", "1")
    influx = {"url": env("INFLUX_URL", required=True), "version": version}
    if version == "2":
        influx.update(token=env("INFLUX_TOKEN", required=True), org=env("INFLUX_ORG", required=True),
                      bucket=env("INFLUX_BUCKET", required=True))
    else:
        influx.update(database=env("INFLUX_DATABASE", "octopus"), retention_policy=env("INFLUX_RETENTION_POLICY"),
                      username=env("INFLUX_USERNAME"), password=env("INFLUX_PASSWORD"))
    return {
        "api_key": env("OCTOPUS_API_KEY", required=True),
        "account": env("OCTOPUS_ACCOUNT_NUMBER", required=True),
        "influx": influx,
        "interval": int(env("POLL_INTERVAL_SECONDS", "3600")),
        "lookback_days": int(env("LOOKBACK_DAYS", "7")),
        "backfill_from": env("BACKFILL_FROM"),
        "forward_days": int(env("FORWARD_RATES_DAYS", "2")),
        "run_once": env("RUN_ONCE", "false").lower() in ("1", "true", "yes"),
        "gas_units": env("GAS_METER_UNITS", "m3").lower(),
        "gas_volume_correction": float(env("GAS_VOLUME_CORRECTION", "1.02264")),
        "gas_calorific_value": float(env("GAS_CALORIFIC_VALUE", "39.5")),
        "economy7": Economy7Window.parse(env("ECONOMY7_NIGHT_UTC", "00:30-07:30")),
        "offpeak_window": LocalWindow.parse(env("OFFPEAK_WINDOW_LOCAL", "23:30-05:30"), env("TZ_NAME", "Europe/London")),
        "smart_charge_threshold": float(env("SMART_CHARGE_THRESHOLD_KWH", "1.5")),
        "skip_meters": {s.strip() for s in env("SKIP_METERS", "").split(",") if s.strip()},
    }


def main():
    logging.basicConfig(level=env("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    config = load_config()
    octopus = Octopus(config["api_key"])
    collector = Collector(octopus, InfluxWriter(config["influx"]), config)
    backfill = parse_time(config["backfill_from"]) if config["backfill_from"] else None

    while True:
        failures = 0
        try:
            meters = [m for m in discover_meters(octopus, config["account"])
                      if not {m.point_id, m.serial} & config["skip_meters"]]
            if not meters:
                log.warning("No meters found on account %s", config["account"])
            now = datetime.now(UTC)
            start = (backfill or now - timedelta(days=config["lookback_days"])).replace(minute=0, second=0, microsecond=0)
            end = now + timedelta(days=config["forward_days"])
            # Work in 30-day chunks so a long backfill stays within sensible request/write sizes.
            chunk_start = start
            while chunk_start < end:
                chunk_end = min(chunk_start + timedelta(days=30), end)
                failures += collector.run_once(meters, chunk_start, chunk_end)
                chunk_start = chunk_end
            if any(m.fuel == "electricity" and m.direction == "import" for m in meters):
                try:
                    collector.collect_ev_sessions()
                except Exception as error:  # optional data; never fail the cycle for it
                    log.warning("Could not collect EV charging sessions: %s", error)
            if failures == 0:
                backfill = None
        except Exception as error:
            log.error("Collection cycle failed: %s", error)
            failures += 1
        if config["run_once"]:
            sys.exit(1 if failures else 0)
        time.sleep(config["interval"])


if __name__ == "__main__":
    main()
