<img src="icon.png" alt="octopus-influx icon" width="96" align="right">

# octopus-influx

[![CI](https://github.com/jgriffiths014/octopus-influx/actions/workflows/ci.yml/badge.svg)](https://github.com/jgriffiths014/octopus-influx/actions/workflows/ci.yml) [![Docker Hub](https://img.shields.io/docker/v/gogglebox666/octopus-influx?label=docker%20hub)](https://hub.docker.com/r/gogglebox666/octopus-influx)

A small collector that pulls Octopus Energy data into **your existing InfluxDB**. It does not include Grafana or InfluxDB containers, unlike `yansonb/octograph`. It has no dependencies beyond the Python standard library.

On each poll (hourly by default) it:

- Discovers your electricity import/export and gas meters and their tariff history from your account number
- Re-fetches the last `LOOKBACK_DAYS` of half-hourly consumption. Late smart-meter data is filled in, and rewrites are idempotent.
- Prices every half hour with the tariff in force at the time, including Agile, Go, Economy 7, fixed, Outgoing and tariff switches
- Writes unit rates, including Agile prices for tomorrow once published, and daily standing charges

## Measurements

| Measurement | Tags | Fields |
|---|---|---|
| `electricity_consumption` / `gas_consumption` | `mpan`/`mprn`, `serial`, `direction` (import/export), `tariff_code` | `consumption` (raw meter units), `consumption_kwh`, `unit_rate` (p/kWh inc VAT), `cost` (£), `standing_charge_cost` (£, 1/48 of the daily charge), `total_cost` (£, cost + standing), `smart_charge` (1 when repriced as a smart-charge slot), `ev_kwh`/`home_kwh`/`ev_cost`/`home_cost` (electricity import) |
| `ev_charging_sessions` | `device_id`, `device_name`, `type` | `energy_added_kwh`, `duration_hours` (Octopus smart-charging sessions, timestamped at plug-in) |
| `electricity_unit_rates` / `gas_unit_rates` | `mpan`/`mprn`, `direction`, `rate_type` (standard/day/night), `tariff_code` | `value_inc_vat` (p/kWh), one point per half hour |
| `electricity_standing_charges` / `gas_standing_charges` | `mpan`/`mprn`, `direction`, `tariff_code` | `value_inc_vat` (p/day), `cost` (£/day) |

For export meters, `cost` is what Octopus pays you.

## Quick start

Create the database first if you need one, e.g. `influx -execute 'CREATE DATABASE octopus'` for InfluxDB 1.x. Then:

```sh
docker run -d --name octopus-influx --restart unless-stopped \
  -e OCTOPUS_API_KEY=sk_live_... -e OCTOPUS_ACCOUNT_NUMBER=A-XXXXXXXX \
  -e INFLUX_URL=http://192.168.1.10:8086 -e INFLUX_DATABASE=octopus \
  -e BACKFILL_FROM=2025-01-01T00:00:00Z \
  gogglebox666/octopus-influx:latest
```

- **API key:** find it at <https://octopus.energy/dashboard/new/accounts/personal-details/api-access>.
- **`BACKFILL_FROM`:** optional one-off history import, processed in 30-day chunks. The import is safe to repeat, but it re-runs every time the container starts, so remove it once the history is loaded.
- **Testing:** add `-e RUN_ONCE=true` and use `--rm` instead of `-d` to do a single collection run and exit.
- **InfluxDB 2.x:** set `INFLUX_VERSION=2` plus `INFLUX_ORG`, `INFLUX_BUCKET` and `INFLUX_TOKEN`.

### Unraid

Search for **octopus-influx** in **Apps** (Community Applications) once it's listed. Until then, download [`templates/octopus-influx.xml`](templates/octopus-influx.xml) to `/boot/config/plugins/dockerMan/templates-user/`, then go to **Docker → Add Container → Template: octopus-influx** and fill in your details.

## Grafana dashboard

A ready-made dashboard is in [`grafana/octopus-influx-dashboard.json`](grafana/octopus-influx-dashboard.json). It needs Grafana 10.4 or later and was tested on 13.4.

1. In Grafana, go to **Dashboards → New → Import** and upload the file.
2. Pick an **InfluxQL** InfluxDB data source. It can point at any database, because the queries name the database explicitly.
3. If the collector writes to a database other than `octopus`, change the **Database** box at the top of the dashboard.

It includes:
- **Total electricity** shows combined home and EV usage and cost for the selected range. Cost includes standing charges.
- **Home electricity** shows usage and cost totals, daily averages, and daily charts. The cost chart shows standing charges separately, and the cost cards cover usage only.
- **EV charging** shows EV usage and cost totals, daily averages, daily charts, the effective charging rate, smart-charge half-hours, and Octopus's charging sessions.
- **Prices** shows upcoming and historical prices, the current price, standing charge and tariff, the effective electricity rate, and half-hourly usage against the unit price.
- **Gas** shows usage, cost and effective rate, with daily usage and cost charts.
- **Monthly summary:** cost and energy for the last 12 months.

Daily averages use days with data in the selected range, including any partial days.

## Configuration

| Variable | Default | Notes |
|---|---|---|
| `OCTOPUS_API_KEY`, `OCTOPUS_ACCOUNT_NUMBER` | required | |
| `INFLUX_URL` | required | |
| `INFLUX_VERSION` | `1` | `1` uses `INFLUX_DATABASE`, `INFLUX_RETENTION_POLICY`, `INFLUX_USERNAME`, `INFLUX_PASSWORD`. `2` uses `INFLUX_ORG`, `INFLUX_BUCKET`, `INFLUX_TOKEN`. |
| `POLL_INTERVAL_SECONDS` | `3600` | |
| `LOOKBACK_DAYS` | `7` | |
| `FORWARD_RATES_DAYS` | `2` | How far ahead to write unit rates |
| `BACKFILL_FROM` | | ISO date for a one-off history import |
| `GAS_METER_UNITS` | `m3` | `m3` (SMETS2) is converted to kWh with `GAS_VOLUME_CORRECTION` (1.02264) and `GAS_CALORIFIC_VALUE` (39.5; check your bill for your local value). Use `kWh` for SMETS1. |
| `SMART_CHARGE_THRESHOLD_KWH` | `1.5` | Intelligent tariffs only, `0` disables |
| `ECONOMY7_NIGHT_UTC` | `00:30-07:30` | Only used for two-rate (`E-2R-`) tariffs |
| `OFFPEAK_WINDOW_LOCAL` | `23:30-05:30` | UK local time. See "Intelligent Octopus Go" below. |
| `SKIP_METERS` | | Comma-separated MPAN/MPRN/serials |
| `RUN_ONCE` | `false` | |
| `LOG_LEVEL` | `INFO` | |

## Example queries

InfluxQL, daily electricity cost:

```sql
SELECT sum("cost") FROM "electricity_consumption" WHERE "direction"='import' AND $timeFilter GROUP BY time(1d) tz('Europe/London')
```

Flux, Agile prices for today and tomorrow:

```flux
from(bucket: "octopus/autogen")
  |> range(start: today(), stop: 2d)
  |> filter(fn: (r) => r._measurement == "electricity_unit_rates" and r._field == "value_inc_vat")
```

## Intelligent Octopus Go

Some Intelligent Octopus Go tariffs (`IOG-SMB-...`) have no public price list.

- **Price stand-in:** the collector first uses the matching public `INTELLI-...` tariff, which has the same prices and time bands.
- **Account fallback:** if that isn't available, it reads the account's rates from the Octopus GraphQL account API. That API lists the prices but not the times they apply, so the lower price is used inside `OFFPEAK_WINDOW_LOCAL` (UK local time) and the higher one outside it.
- **Smart charging:** Octopus doesn't expose past smart-charge slots ("dispatches"), which are billed at off-peak for the whole home. As a heuristic, on Intelligent tariffs any peak half-hour above `SMART_CHARGE_THRESHOLD_KWH` (default 1.5 kWh, i.e. EV charging) is priced at off-peak and flagged with the `smart_charge=1` field. Set the threshold to `0` to disable this.

**EV vs home split:** half-hours above the threshold count as EV charging, after subtracting the typical household load (the median of the other half-hours). This goes into `ev_kwh` and `home_kwh`, plus the matching costs. For individual sessions it came within about 2% of Octopus's own session totals. Over a 30-day window it ran about 4% high. Octopus's charging sessions are also stored in `ev_charging_sessions`. Octopus only keeps about a month of them, so they build up in InfluxDB from the deployment date onward.

In testing against a year of real statements, costs were within ±2% of the bill and the kWh figures matched exactly.

## Limitations

- Smart-charge pricing is a heuristic (see above). EV charging you start yourself during peak, outside Octopus's control, will be priced off-peak too.
- Smart meter consumption usually appears in the API a day or more late. This is normal, and `LOOKBACK_DAYS` fills it in.

## Development

- **Tests:** run `python -m unittest` from the repo root.
- **Releases:** pushing a tag like `v1.0.1` makes GitHub Actions run the tests and publish `linux/amd64` and `linux/arm64` images to Docker Hub. This needs the `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` repository secrets.

## Contributing

Issues and pull requests are welcome, especially for tariffs that aren't priced correctly. Please include the tariff code from the logs. Never include your API key or account number.

## License

[MIT](LICENSE)
