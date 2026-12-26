# pyentsog-client
*This project is independent and not affiliated with or endorsed by ENTSOG.*
*It was built to make research data extraction from ENTSOG less burdensome and more reproducible: every request is rate-limited and logged.*

[![CI](https://github.com/hmorao95/pyentsog-client/actions/workflows/ci.yml/badge.svg)](https://github.com/hmorao95/pyentsog-client/actions/workflows/ci.yml)
[![Docs](https://github.com/hmorao95/pyentsog-client/actions/workflows/docs.yml/badge.svg)](https://github.com/hmorao95/pyentsog-client/actions/workflows/docs.yml)
[![PyPI](https://img.shields.io/pypi/v/pyentsog-client.svg)](https://pypi.org/project/pyentsog-client/)
[![Downloads](https://static.pepy.tech/badge/pyentsog-client/month)](https://pepy.tech/projects/pyentsog-client)
[![GitHub release](https://img.shields.io/github/v/release/hmorao95/pyentsog-client)](https://github.com/hmorao95/pyentsog-client/releases)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Checked with mypy](https://img.shields.io/badge/mypy-checked-2a6db2.svg)](https://mypy-lang.org/)
[![zizmor](https://img.shields.io/badge/%F0%9F%8C%88-zizmor-white?labelColor=white)](https://zizmor.sh/)
[![Keep a Changelog](https://img.shields.io/badge/changelog-Keep%20a%20Changelog-orange.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A small, typed Python wrapper for the
[ENTSOG Transparency Platform](https://transparency.entsog.eu/), the European
gas transmission data that TSOs publish under Regulation (EC) 715/2009.

The platform's keyless REST API serves physical flows, nominations,
renominations, allocations, firm and interruptible capacities, interruptions
and gas quality by interconnection point and operator, daily flows summed by
balancing zone, and the reference lists of operators, points, balancing zones
and interconnections. This wrapper handles its habits for you:

- Fetches point data (`operationaldatas`) and zone data (`aggregateddata`)
  into typed `pandas` DataFrames, **one calendar month per request** (as
  ENTSOG asks) and paging within each month.
- Treats the API's "No result found" 404 as an empty result, pages correctly
  although the server drops rows from pages after cutting them, and turns the
  "query too heavy" HTML page into a short error.
- Dates are inclusive **gas days** (06:00 to 06:00 CET) for both daily and
  hourly data, although the API's `to` is inclusive for one and exclusive for
  the other; times come back as UTC timestamps.
- Lists operators, balancing zones, connection points, interconnections and
  operator point directions, with ready-made `pointDirection` keys, so the
  cross-border points between two zones are one call away.
- Reshapes to a tidy long shape with units, returns polars on request, exports
  to CSV/Excel/Parquet/JSON and keeps a tidy CSV current with incremental
  upserts (re-fetches a look-back window, appends new days, overwrites
  revised values).
- Reads any other endpoint (interruptions, urgent market messages, CMP data,
  tariffs) with `query`.
- Keeps to one request per second and retries throttled or failed calls.
  Nothing is cached on disk: every call asks the API.

No API key is needed.

## Quickstart

```bash
pip install pyentsog-client      # or: uv add pyentsog-client

# The cross-border points from Spain to France, with their point-direction keys
pyentsog-client interconnections --from-zone ES --to-zone FR

# Daily physical flows Spain -> France at VIP Pirineos in 2024, saved to outputs/
pyentsog-client physical-flows --start 2024 --end 2024 --point-directions ES-TSO-0006ITP-00304exit --tidy --out pirineos.csv
```

A bare output filename is written into an `outputs/` folder under the current
directory (in a clone its contents are gitignored). Pass a path with a
directory to write elsewhere. The import name is `pyentsog`; its shared
plumbing, [wrapkit](https://github.com/hmorao95/wrapkit), comes from PyPI.

To work on a clone, you need [git](https://git-scm.com/downloads) and
[uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/hmorao95/pyentsog-client.git
cd pyentsog-client
uv sync
```

## Usage from Python

```python
from pyentsog import EntsogClient

client = EntsogClient()

# Reference data
client.balancing_zones()  # 48 zones; "ES" works for ES---------
client.operators("ES")  # TSOs, storage and LNG operators, ...
client.connection_points()  # interconnection points, LNG, storage, ...
client.point_directions(point="ITP-00304")  # operator x point x direction
pirineos = client.interconnections(from_zone="ES", to_zone="FR")

# Point data; dates are inclusive gas days or periods (2024, 2024-Q2, 2024-06, a day)
flows = client.physical_flows(
    "2023", "2024", point_directions=pirineos["from_point_direction"]
)
hourly = client.physical_flows(
    "2024-01", "2024-01", "ES-TSO-0006ITP-00304exit", period_type="hour"
)
caps = client.capacities(
    "2024", point_directions="FR-TSO-0002ITP-00304entry", tidy=True
)
noms = client.operational_data(
    ["Nomination", "Renomination"], "2024-06", operators="ES-TSO-0006"
)

# Zone data: daily flows by balancing zone, operator, direction and adjacent system
spain = client.aggregated_data("2024", zones="ES", direction="exit", tidy=True)

# Any other endpoint
client.query(
    "interruptions",
    {"from": "2024-01-01", "to": "2024-01-31", "operatorKey": "ES-TSO-0006"},
)

# Export and incremental update (always the tidy shape)
client.to_parquet(
    "flows.parquet",
    "operational",
    indicators="Physical Flow",
    start="2024",
    points="ITP-00304",
)
client.update_csv(
    "pirineos.csv",
    "operational",
    indicators="Physical Flow",
    point_directions="ES-TSO-0006ITP-00304exit",
    start="2023",
)
```

Both operators at a cross-border point report it, one the exit and the other
the entry, so pick one side (`from_point_direction` or `to_point_direction`)
to avoid counting a flow twice. Indicator names are case-sensitive on the
platform; these methods accept any capitalisation and fix it
(`client.indicators()` lists them). A single string is one value; pass a
list (or a DataFrame column) for several.

## Data

### Reference data

| Method | Endpoint | What |
|---|---|---|
| `operators(country)` | `operators` | TSOs, storage, LNG, distribution and other operators, keyed `ES-TSO-0006` |
| `balancing_zones()` | `balancingzones` | Balancing zones, keyed `ES---------`, `FR----------`, `DE-THE-----` |
| `connection_points()` | `connectionpoints` | The main points on the platform's map (`ITP-`, `LNG-`, `UGS-`, `PRD-`, `DIS-`, `FNC-`, `VTP-`) |
| `interconnections(...)` | `interconnections` | Exit system to entry system, per point and direction, with `from_point_direction` and `to_point_direction` |
| `point_directions(operator, point, has_data)` | `operatorpointdirections` | Every operator, point and direction, sub-points included, with `point_direction` |
| `indicators()` | (static) | The indicators, spelled as the API expects |

They return the main columns in snake_case; `full=True` returns every field.
Balancing-zone and country filters ignore case and the zone keys' trailing
dashes (`"ES"`, `"FR"`, `"de-the"`).

### Point data

`operational_data(indicators, start, end, point_directions, points, operators, direction, period_type)`
reads `operationaldatas`; `physical_flows(...)` and `capacities(...)` fix the
indicators.

| Group | Indicators |
|---|---|
| flow | `Physical Flow`, `Nomination`, `Renomination`, `Allocation` |
| capacity | `Firm Technical`, `Firm Booked`, `Firm Available`, `Interruptible Total`, `Interruptible Booked`, `Interruptible Available` |
| interruption | `Planned interruption of firm capacity`, `Unplanned interruption of firm capacity`, `Planned interruption of interruptible capacity`, `Actual interruption of interruptible capacity` |
| quality | `GCV`, `Wobbe Index`, `Methane Content`, `Hydrogen Content`, `Oxygen Content` |
| cmp | `Available through Oversubscription`, `Available through Surrender`, `Available through UIOLI long-term`, `Available through UIOLI short-term` |

Energy comes in `kWh/d` (daily) or `kWh/h` (hourly) and calorific values in
`kWh/Nm3`, as the operators report them. Filter as tightly as you can:
ENTSOG stops any query after 60 seconds and recommends `point_directions`
(`ES-TSO-0006ITP-00304exit`: operator, point and direction) over a bare
point key.

Capacities come as records that hold for days, months or years. The default
frame keeps one row per record, which holds from `gas_day` up to `period_to`; a
capacity already in force on `start` has an earlier `gas_day`. `tidy=True` gives
one row for every gas day from `start` to `end`, which is what you want for a
daily series. Capacities are published ahead: give an `end` in the future to get
those.

### Zone data

`aggregated_data(start, end, zones, countries, operators, direction, adjacent_systems, indicators)`
reads `aggregateddata`: daily sums by balancing zone, operator, direction and
adjacent system, which is either the neighbouring zone
(`TransmissionFR----------`) or `LNG Terminals`, `Storage`, `Production`,
`Final Consumers`, `Distribution`, ... The indicators are `Physical Flow` (the
default), `Nomination/Renomination` and `Allocation`. Spain's exports to
France are `zones="ES", direction="exit", adjacent_systems="TransmissionFR----------"`.

### Other endpoints

`query(endpoint, params, max_rows)` reads any endpoint into a snake_case
frame, paging automatically: `interruptions`, `urgentmarketmessages`,
`cmpauctions`, `cmpunavailables`, `cmpunsuccessfulrequests`, `tariffsfulls`,
`tariffssimulations`, `aggregateinterconnections`. Every field works as an
equality filter (values are case-sensitive; several values are separated by
commas).

## Gas days and time zones

The platform publishes gas days, which run from 06:00 to 06:00 Central
European (summer) time. `start` and `end` name gas days, both inclusive;
`end="2024"` runs through gas day 2024-12-31, and no `end` means today.

A daily record is dated by the day the operator wrote, also when its gas day
starts at another hour: Romania and Finland report 05:00 for part of the data,
France 07:00 or 08:00. Version 0.3.0 and earlier dated the days that start at
05:00 one day early; the changelog says how to correct a stored file.

ENTSOG archives old gas days and serves about the last five years: on 26
December 2026, 1 January 2021 was still there and 31 December 2020 was not. An
earlier `start` is an error (HTTP 404) that says so.

The default frames carry `gas_day` (a date) plus `period_from` and
`period_to` as UTC timestamps. In the tidy shape `date` is the gas day for
daily data and the hour's start in UTC (timezone-naive) for hourly data.
The API's `timezone` parameter is not used: the manual says only `WET`
converts reliably, and `UTC` is accepted but ignored.

## Request limits

ENTSOG publishes no numeric limit. Its
[terms of use](https://www.entsog.eu/sites/default/files/2026-11/LAG0689-26_ENTSOG%20TP%20Privacy%20%20TC%20of%20Use_final.pdf)
(LAG0689-26, Rev. 3, 10 November 2026; read 19 December 2026) allow automated
download through the platform's API, under limits ENTSOG may set in its API
User Manual (art. 5.7). They do not permit automatic extraction or other use
that slows the platform down, and let ENTSOG block users who download 7.5
times more than the average user of the same category (art. 5.6). This client
keeps to one request per second (`RATE_LIMIT` in `pyentsog`).

Every network request waits its turn: each month chunk (`chunk_months`), each
5,000-row page and each retry. All clients in one
process share the same budget; separate processes do not coordinate with each
other.

To go slower, pass a lower rate, e.g. `EntsogClient(requests_per_second=0.5)`.
`None` or `0` means one per second, not "no throttle". A faster rate raises
`RateLimitError` when the client is built.

A 429, 502, 503 or 504 answer or a dropped connection is retried with
exponential back-off (`max_retries`); a `Retry-After` of up to 120 s is
honoured in full, a longer one is not retried. The platform's "500 Internal
Server Error" page, which means the query was too heavy, is not retried:
narrow the query instead.

## Output shapes

### Tidy output

`tidy=True` on the point- and zone-data methods returns the long shape shared
by these wrappers:

| Column | Holds |
|---|---|
| `date` | the gas day, or the hour's start in UTC for hourly data (`datetime64[ns]`) |
| point data | `indicator`, `point_key`, `point_label`, `operator_key`, `operator_label`, `direction_key` |
| zone data | `indicator`, `bz_key`, `bz_short`, `operator_key`, `operator_label`, `direction_key`, `adjacent_systems_key`, `adjacent_systems_label` |
| `value` | float; records without a value are dropped |
| `unit` | `kWh/d`, `kWh/h`, `kWh/Nm3`, ... |

Rows are sorted by the dimensions, then `date`. A record that holds for several
gas days, such as a capacity, gives a row for each. The default output keeps every
field of the API, in snake_case, typed, including records without a value
(exemptions, and stray one-hour records the platform files among daily
data). The yes/no fields `is_cmp_relevant`, `is_cam_relevant` and `is_archived`
are nullable booleans, missing for exemptions.

### Polars

With the extra installed (`pip install "pyentsog-client[polars]"`), `as_polars=True` on the
point- and zone-data methods returns a `polars.DataFrame`, with or without
`tidy`.

### Incremental updates

`update_csv(path, dataset, ...)` keeps a tidy CSV of `operational` or
`aggregated` data. The first run writes the full extract from `start`. Operators
revise provisional values, so later runs re-fetch from `lookback_days` (90 by
default) before the last stored date (before today, if the file holds capacities
published ahead), though never from before the file's first date. They upsert on
`date` and the keys (indicator, point, operator and direction; for zone data,
zone, operator, direction and adjacent system), and leave the file untouched when
nothing changed. `update_csv` returns only the new/revised rows. The update is
wrapkit's `update_frame`: keep the dataset and `period_type` the same on every
run, since a file of the other dataset or period type raises
`wrapkit.incremental.SchemaChangeError`.
`new_observations(existing, dataset, ...)` returns that delta for a DataFrame
or CSV path without writing anything.

A file with capacities written by version 0.3.0 or earlier holds each value on
the first gas day of its period only. It raises the same error, and the message
gives the `lookback_days` that completes it, from the first row in the file. If
the file was begun with an earlier `start`, give that `start` instead. When ENTSOG
has archived the file's first gas days it cannot be completed: write a new extract
to another file.

An update overwrites and adds rows but never deletes one. A value that ENTSOG
withdraws without a replacement, such as a booking that is cut short, stays in the
file. To drop such rows, write a new extract to another file.

Selections can grow. A value of `indicators`, `point_directions`, `points`,
`zones`, `operators`, `direction` or `adjacent_systems` that the file does not
hold yet is fetched from the file's first date; the rest keeps to the look-back
window, and a run that adds nothing makes no extra request. A value for which
ENTSOG has no data is asked for over that whole range on every run, with a
warning in the log. When `countries` changes or a filter is dropped, the file
cannot tell which series are missing: their rows of the look-back window are
stored and a `UserWarning` says how to add the earlier ones, by running
`update_csv` once with the file's first date as `start` (on the command line,
with a larger `--lookback-days`). A `start` you give is used as it is.

Late reports are caught up. The window counts from the last date in the whole
file, or from today if that is earlier; a stored series that ends before it,
such as a point whose operator reports months after the others, is read again
from its own last date, in separate requests narrowed to the late series. This
holds for a year: a series whose last row is more than 366 days before the
window, such as a closed point, counts as ended and is not asked for, and the
log names it. If new rows of it turn up in the window, it is read again from its
last date, so it has no gap. To ask for it anyway, run `update_csv` once with a
`start` before its last date (on the command line, with a larger
`--lookback-days`). Do the same for a gap that is already in the middle of a
stored series, which cannot be seen.

Gas days that ENTSOG has archived stay in a stored file, but cannot be fetched
for a series added later. The update takes what is still served and a
`UserWarning` names the gas days left out.

```python
client.update_csv("spain.csv", "aggregated", zones="ES", start="2023")
delta = client.new_observations(
    "pirineos.csv",
    "operational",
    indicators="Physical Flow",
    point_directions="ES-TSO-0006ITP-00304exit",
    start="2026-10",
)
```

## Command line

Every method of the CLI is a subcommand; run `uv run pyentsog-client --help`.

```bash
uv run pyentsog-client indicators
uv run pyentsog-client balancing-zones
uv run pyentsog-client operators --country ES
uv run pyentsog-client connection-points --out points.csv
uv run pyentsog-client interconnections --from-zone ES --to-zone FR
uv run pyentsog-client point-directions --point ITP-00304 --has-data

uv run pyentsog-client physical-flows --start 2024-01 --point-directions "ES-TSO-0006ITP-00304exit,FR-TSO-0002ITP-00304exit"
uv run pyentsog-client physical-flows --start 2024-01-15 --end 2024-01-15 --points ITP-00304 --period-type hour --tidy
uv run pyentsog-client capacities --start 2024 --point-directions FR-TSO-0002ITP-00304entry --out caps.parquet
uv run pyentsog-client operational-data "Nomination;Renomination" 2024-06 --operators ES-TSO-0006 --out noms.xlsx
uv run pyentsog-client aggregated-data --start 2024 --zones ES --direction exit --tidy

uv run pyentsog-client query interruptions --params "from=2024-01-01&to=2024-01-31&operatorKey=ES-TSO-0006"
uv run pyentsog-client update-csv pirineos.csv operational --indicators "Physical Flow" --point-directions ES-TSO-0006ITP-00304exit --start 2023
```

Arguments that take several values separate them with `;` or `,`. Printed
point and zone data show their main columns; `--out` writes every column and
picks the format from the suffix (`.csv`, `.xlsx`, `.parquet`, `.json`). A
failed command prints a one-line `Error: ...` and exits with code 1.

## Logging

The library logs to the `pyentsog` logger and stays silent until you attach a
handler. Requests, throttle sleeps, each page and each month go
out at `DEBUG`; retries after a 429/5xx answer at `WARNING`; one summary line
per fetch, export or incremental update at `INFO`.

```python
import logging

logging.basicConfig(format="%(asctime)s %(name)s %(levelname)s %(message)s")
logging.getLogger("pyentsog").setLevel(logging.INFO)
```

On the command line, two flags work with any command (before or after it):

```bash
# Colored log lines on stderr; stdout keeps only the command's output
uv run pyentsog-client physical-flows --start 2024 --points ITP-00304 --log-level info

# Also append a full DEBUG log with timestamps (bare names go to outputs/)
uv run pyentsog-client update-csv spain.csv aggregated --zones ES --start 2023 --log-file entsog.log
```

`--log-level` takes `debug`, `info`, `warning` (the default, which keeps the
CLI quiet) or `error`. When a command fails, the full traceback goes to the log
(visible with `--log-level debug`, always kept in `--log-file`).

## Layout

<!-- docs-layout-start -->

The package follows the [layout shared by every wrapkit-based
wrapper](https://github.com/hmorao95/wrapkit#wrapper-layout): `client.py` is
the only module that makes HTTP requests and `cli.py` holds the command line
and its entry point `pyentsog.cli:cli`.

```text
src/pyentsog/
  __init__.py         Public package interface for `pyentsog`.
  __main__.py         Run the command-line interface as `python -m pyentsog`.
  cli.py              Command-line interface of `pyentsog`, built with
                      python-fire.
  client.py           Client and helpers for the ENTSOG Transparency Platform
                      API.
  frames.py           Shape API rows into frames; no HTTP.
  incremental.py      Compare a stored CSV with what is asked for, so
                      `update_csv` fetches missing history; no HTTP.
  indicators.py       The ENTSOG indicators, spelled as the API expects; no
                      HTTP.
  models.py           Typed records of `pyentsog`: the time-series datasets and
                      the period type.
  parsing.py          Pure helpers that read the ENTSOG API's answers and the
                      caller's filters; no HTTP.
tests/
  conftest.py         Shared pytest fixtures.
  fakes.py            A fake ENTSOG service and a fake HTTP session for the
                      tests.
  test_cli.py         Tests for `pyentsog.cli`; the network is faked
                      throughout.
  test_client.py      Tests for `pyentsog.client`; the network is faked
                      throughout.
  test_frames.py      Tests for `pyentsog.frames`: typed frames and the tidy
                      shape; no network.
  test_incremental.py  Tests for `pyentsog.incremental`: filters added to a
                      stored CSV.
  test_indicators.py  Tests for `pyentsog.indicators`.
  test_init.py        Tests for the package interface: exports and versions.
  test_live.py        Live smoke test against the real ENTSOG API (run with
                      `pytest -m live`).
  test_main.py        Tests for `python -m pyentsog`.
  test_models.py      Tests for `pyentsog.models`.
  test_parsing.py     Tests for `pyentsog.parsing`; no network.
  fixtures/           Recorded or synthetic answers; NOTICE.md gives their
                      source.
docs/                 Sphinx site.
```

<!-- docs-layout-end -->

## Development

```bash
uv sync
uv run pytest               # network-mocked tests + coverage
uv run pytest -m live       # one smoke test against the real API
```

Full quality gate (mirrors CI):

```bash
uv run ruff check . && uv run ruff format --check .
uv run codespell src tests README.md CHANGELOG.md
uv run deptry src
uv run interrogate -c pyproject.toml src tests   # docstring coverage >= 95%
uv run mypy
uv run ty check
uv run pytest
uv run --group docs sphinx-build -W --keep-going -b html docs docs/_build/html
```

The package needs Python 3.12 or later. In a clone, `uv sync` uses Python
3.12, set in `.python-version` (uv downloads it if needed).

## Citation

If you use this wrapper, please cite it (see [CITATION.cff](CITATION.cff)):

> Morão, H. (2026). *pyentsog-client* (v0.4.0) [Software].
> https://github.com/hmorao95/pyentsog-client

Please also credit the data source in the form ENTSOG's terms require (see
[Data and terms](#data-and-terms)): "ENTSOG TP [section] [DD-MM-YYYY]
https://transparency.entsog.eu/". The data are published by the transmission
system operators.

## Data and terms

The MIT License covers this code only, not the data.

Data: European Network of Transmission System Operators for Gas (ENTSOG),
[Transparency Platform](https://transparency.entsog.eu/); the operators
publish their own data there. Use is governed by the
[ENTSOG TP Privacy & Terms and Conditions of Use](https://www.entsog.eu/sites/default/files/2026-11/LAG0689-26_ENTSOG%20TP%20Privacy%20%20TC%20of%20Use_final.pdf)
(LAG0689-26, Rev. 3, 10 November 2026; read 19 December 2026), linked from
ENTSOG's [privacy policy and terms of use](https://www.entsog.eu/privacy-policy-and-terms-use)
page:

- All rights in the content belong to ENTSOG, its members or the credited
  provider; rights are reserved unless the terms say otherwise (art. 3).
- Use of the platform and its data must comply with the TP User Manual and
  the API User Manual (art. 4).
- You may download, store and use the content in good faith, keeping any
  copyright and proprietary notices (art. 5.1). The terms grant no right to
  redistribute it: do not commit or share downloaded extracts without
  ENTSOG's permission (info@entsog.eu or transparency@entsog.eu, art. 5.4).
- Cite the source and the download date (art. 5.2):
  "ENTSOG TP [DD-MM-YYYY] https://transparency.entsog.eu/". Do not use the
  ENTSOG or ENTSOG TP name in a way that suggests sponsorship or endorsement.
- ENTSOG may ask you, regularly and at least once a year, for statistics on
  the circulation of the information or data you use (art. 5.3).
- Automated download through the platform's API, which this package calls
  (`/api/v1`), is allowed if the terms are respected, under limits ENTSOG may
  set in the API User Manual (art. 5.7). Automatic extraction or other use
  that slows the platform down is not permitted: ENTSOG may block, without
  notice, its author or anyone who downloads 7.5 times more than the average
  user of the same category, and may claim damages (art. 5.6). See
  [Request limits](#request-limits).
- ENTSOG disclaims liability for data you alter, summarise or process
  (art. 5.5) and for the data's accuracy (art. 7).
- ENTSOG may change the terms at any time without notice; changes bind you
  once posted (art. 11). Belgian law applies (art. 12).

The files in `tests/fixtures/` are synthetic: made-up codes, names and values
in the API's shape (see `tests/fixtures/NOTICE.md`).

This project is independent and not affiliated with or endorsed by ENTSOG.
