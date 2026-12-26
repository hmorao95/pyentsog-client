# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com),
and this project adheres to [Semantic Versioning](https://semver.org).

## [Unreleased]

### Fixed

- Gas days that an operator starts at 05:00 Central European time were dated one
  day early, in every version so far. This concerns the Romanian operator
  (`RO-TSO-0001`) on the gas days 31 October 2021 to 26 March 2022, 30 October
  2022 and 29 October 2023, in point and zone data, and Finnish zone data and
  calorific values (seen on 15 December 2021; how long it lasted is not known).
  For Romania, 11 November 2022 to 19 October 2023 and the days after 5 November
  2024 were not looked at.
  In the tidy shape 30 October 2021 held the value of 31 October, every day after
  it the value of the next day, and 26 March 2022 was missing; a single day asked
  for alone came back empty. Daily data now carry the day the operator wrote. In
  the default shape this also moves the records without a value (exemptions) that
  some other operators start between 03:00 and 05:00.

  **Fetch the affected data again before 31 December 2026.** ENTSOG removes data
  older than about five years, and the autumn of 2021 may go at the turn of the
  year:

  - A tidy CSV: delete the shifted rows first, then fetch them again with this
    version. An update alone is not enough: it overwrites and adds rows but
    deletes none, so where a series begins in that winter or has a gap in it, a
    shifted row would stay beside the right ones, one day early. Keep a copy of
    the file until the update has worked.

    ```python
    rows = pd.read_csv("flows.csv", dtype=str, keep_default_na=False)
    shifted = rows["operator_key"].eq("RO-TSO-0001") & (
        rows["date"].between("2021-10-30", "2022-03-26")
        | rows["date"].isin(["2022-10-29", "2023-10-28"])
    )
    rows[~shifted].to_csv("flows.csv", index=False)
    # Then the file's usual update, once with this start:
    client.update_csv("flows.csv", "operational", ..., start="2021-10-30")
    ```

    On the command line, give a `--lookback-days` that reaches back to that day
    instead of the start. It does not reach behind the first row left in the
    file: if that is later than the first day you deleted, delete the whole file
    and fetch it again. For the Finnish operator (`FI-TSO-0003`) delete and
    fetch all rows from 1 January 2021 on, the earliest gas day that ENTSOG was
    still seen to serve on 25 December 2026.
  - Any other tidy extract: fetch it again.
  - An extract in the default shape: no new request is needed. Its
    **`period_from` column is right in 0.3.0 as well**: the date in it is the gas
    day; only `gas_day` is one day early. The one row that can be missing is the
    first day asked for.
  - If this version comes too late for you, save the winter with 0.3.0 in the
    default shape (`tidy=False`) from 29 October 2021 on, and use the date of
    `period_from`. Once the data are gone, a tidy file can still be corrected by
    moving those rows one day forward; only the value of 30 October 2021 itself
    (and of 29 October 2022 and 28 October 2023) cannot be recovered from it.
- Capacities were missing on most gas days, in every version so far. ENTSOG
  publishes them as records that hold for days, months or years, and the client
  kept each on the first gas day of its period only: a capacity already in force
  on `start` was left out altogether, and in the tidy shape the others stood on
  one day, without a sign that they went on. For the French entry at VIP Pirineos
  (`FR-TSO-0002ITP-00304entry`) in 2024 the tidy shape had `Firm Technical` on 3
  of 366 gas days, and `Interruptible Booked` on none. Now
  - the tidy shape has one row per gas day asked for, for every record that holds
    on it, and so do `update_csv` and `new_observations`;
  - the default shape keeps one row per record, and now has the records that were
    already in force on `start` too. Their `gas_day` is the first day of the
    period, so it lies before `start`; `period_to` says how long they hold. The
    command line prints `period_to` as well.

  **Fetch every stored extract with capacities again**, from its first day.
  `update_csv` does not mix the two forms: a file whose capacities stand on
  their first gas day only raises `wrapkit.incremental.SchemaChangeError` and is
  left as it was, and the message gives the `lookback_days` that completes it,
  counted from the first row in the file. A capacity already in force on the
  `start` of the first run left no row on that day, so if that `start` was
  earlier than the first row, run `update_csv` once with it instead (on the
  command line, delete the file and fetch it again). The file has to be completed in one run, up to its last gas day: an `end`
  before that raises the same error. A file whose first gas days ENTSOG has
  archived cannot be completed: write a new extract to another file.
- `update_csv` failed for good on a file that begins before the gas days ENTSOG
  still serves (about the last five years), as soon as it was asked for a value
  the file does not hold: a point or indicator added to the selection, one that
  never had data, or a closed point that reported again. New in 0.3.0, so an
  unchanged selection could stop working by upgrading; the points already stored
  were not refreshed either. The archived months are now left out and a
  `UserWarning` names them. A `start` you give yourself is still an error when
  ENTSOG has archived it, and the message now says to give a later one. No file
  has to be fetched again.
- With an `end` in the future, which is how to get capacities published ahead,
  `update_csv` counted its look-back window from the last day booked. Revised
  flows and new bookings around today were not fetched again, and the next run
  without an `end` failed with "start is after end". The window now counts from
  today when the file reaches into the future. **Files updated with an `end` in
  the future**: run `update_csv` once with a `start` at the oldest date that may
  have changed.
- An hourly CSV updated without `period_type` (the default is `"day"`) took in
  daily totals, and the total of a gas day replaced the hour that starts at
  midnight UTC; a daily file updated with `period_type="hour"` was mixed in the
  same way. Such an update now raises `wrapkit.incremental.SchemaChangeError`
  before any request, as this changelog wrongly said of 0.3.0. **Check the `unit`
  column of files kept with `update_csv`**: one with both `kWh/h` and `kWh/d` is
  mixed (for calorific values, look for rows at midnight that do not fit), and
  has to be deleted and fetched again.
- `as_polars=True` and Parquet output failed in the default shape whenever an
  exempted point was among the rows, as for all points of nearly half of the
  operators: ENTSOG writes an empty text in `isCmpRelevant` for those. The
  columns `is_cmp_relevant`, `is_cam_relevant` and `is_archived` now have
  pandas' nullable `boolean` type, with a missing value for an empty text.
- On the command line, `update-csv` ignored `--start` when a first run had found
  nothing and written only the header, and then asked for a start date for ever.
- `query --params` dropped a filter without a value, such as `operatorKey=` from
  an unset shell variable, and asked for all of Europe. It is now an error. A
  separator with nothing after it still changes nothing. A filter given twice, of
  which only the last value was used, is an error as well: write several values in
  one filter, separated by commas.
- On the command line `--start 2026.10` and `--end 2026.10` were read as January
  2026, as the 0 at the end was lost; `2026-10`, as the documentation writes it,
  was right. **Fetch files again whose month was typed with a dot and ends in
  10.**
- A second, identical `update_csv` on a file shorter than the look-back window
  added rows from before the file's first date and reported them as new: a file
  begun on 10 December began in September after the next run. The window now stops
  at the file's first date. The figures were right, so no file has to be fetched
  again. To add earlier days, give a `start` from Python.
- The README's examples start in 2023. They started in 2015 and 2020, of which
  ENTSOG has archived at least 2015, so the `update_csv` example stopped with an
  error.

### Changed

- The lock file for development has wrapkit 0.11.8. The requirement stays
  `wrapkit>=0.11,<0.12`.

## [0.3.0] - 2026-12-24

### Fixed

- A series that was reported later than the look-back window of `update_csv` (90
  days by default) after the others kept a hole in the file, without a warning:
  the days between its last stored row and the window were never fetched. A
  stored series of your selection that ends before the window is now read again
  from its own last date, in separate requests narrowed to such series; without
  any, no request is added. A series that ended more than a year before the
  window, such as a closed point, is not asked for until new rows of it turn up
  in the window, and the log names it.

  **Files that already have such a hole keep it**, as it cannot be seen once
  later rows are stored: run `update_csv` once with a `start` before the hole, or
  on the command line with a `--lookback-days` that reaches back to it.
- A point direction, point, zone, operator, indicator, direction or adjacent
  system added on a later run of `update_csv` got only the rows of the look-back
  window (90 days by default), without a warning, so the file held years of one
  series and three months of the other. A value the file does not hold is now
  fetched from the file's first date. The rest of the selection keeps to the
  look-back window, and a `start` you give is still used as it is. Series that
  come in another way (`countries`, a filter dropped) still get the window only,
  now with a `UserWarning` that says how to add the earlier rows.

  **Check files whose selection grew.** Rows missed by an earlier version are
  not added on their own, as the file already holds the series: run
  `update_csv` once with the file's first date as `start`, or on the command
  line with a `--lookback-days` that reaches back to it.
- `update_csv` without `start` on a file of the other dataset now raises its
  `wrapkit.incremental.SchemaChangeError` before any request.

### Changed

- `update_csv` runs on wrapkit's shared update, `update_frame`, instead of
  chaining the read, select, merge and write steps itself. The look-back
  start, what it adds, keeps and returns, and the file's bytes are unchanged
  (it already wrote through `wrapkit.io.write_frame`), but a stored file with
  other columns (an extract of the other dataset, or of other options) now
  raises `wrapkit.incremental.SchemaChangeError` instead of being merged into
  a mixed file, and the file is left as it was.
- Require wrapkit 0.11 (`wrapkit>=0.11,<0.12`).
- Require wrapkit 0.10 (`wrapkit>=0.10,<0.11`). Every answer the client
  receives is now recorded with its time and hashes, and the client can record
  and replay snapshots; files written through `wrapkit.io.write_frame` are now
  the same bytes on every run and OS (CSV with `\n` line endings).
- CI also runs the tests on Python 3.12 and 3.13 (a `test` job with a
  version matrix), as in the other wrappers.

## [0.2.0] - 2026-12-19

The first release on PyPI (`pip install pyentsog-client`).

### Added

- README section "Data and terms": the MIT License covers the code only; the
  ENTSOG TP Terms and Conditions of Use allow downloading, storing and using
  the data with a dated citation (art. 5.1-5.2), not redistributing it.
- `tests/fixtures/NOTICE.md`, which states that the fixtures are synthetic.

- `RATE_LIMIT`: the request limit the client enforces, one request per second.
  ENTSOG publishes no number; its terms of use allow API download under the
  API User Manual's limits (art. 5.7) and forbid extraction that slows the
  platform (art. 5.6). The README has a new "Request limits" section.

### Changed

- The repository, the distribution and the console script are renamed from
  `entsog-api` to `pyentsog-client`, as in the other wrappers; the import name
  `pyentsog` is unchanged. The User-Agent names `pyentsog-client`.
- "Data and terms" and "Request limits" follow ENTSOG's current terms of use
  (LAG0689-26, Rev. 3, 10 November 2026), which replace the 2016 terms
  (TRA0285-16). They expressly allow automated download through the API
  (art. 5.7), and add the duty to follow the TP and API User Manuals
  (art. 4), the statistics request (art. 5.3) and the revision clause
  (art. 11). `RATE_LIMIT.source` cites them.
- Every import carries a comment on what the module uses it for, and every
  docstring summary starts with "This module", "This class", "This method" or
  "This function".
- Require wrapkit 0.9 (`wrapkit>=0.9,<0.10`).
- Require wrapkit 0.8 (`wrapkit>=0.8,<0.9`).
- `EntsogClient` is built on wrapkit's `BaseClient` (`wrapkit.client`), which
  now provides the session, the User-Agent, the timeout, the shared throttle
  and the retries; this needs wrapkit 0.7 (`wrapkit>=0.7,<0.8`). The constructor, methods, return values, errors and
  their messages, the log lines, the rate limit and the CLI are unchanged; the
  client still keeps no cache. Small differences:
  - the User-Agent names the installed version (`entsog-api/0.2.0`; it said
    `0.1`), and it is added to each request instead of being stored in the
    headers of the session the client creates;
  - a session passed in keeps its own User-Agent, as before, but one that
    carries only the stock `python-requests` User-Agent now sends the
    client's;
  - a transport error is re-raised as the same `requests` exception type,
    without the original chained to it;
  - `session` is a read-only property (it was a plain attribute), and the
    client gains `user_agent`, `base_url` and `retries` attributes, a
    `close()` method and `with` support (closing a session it created, never
    one passed in).
- Require wrapkit 0.7 (`wrapkit>=0.7,<0.8`).
- Require wrapkit 0.6 (`wrapkit>=0.6,<0.7`), whose `write_frame`
  refuses Excel output to a `.xls` name instead of writing an `.xlsx`
  workbook under it.
- Code moved to the standard wrapper layout: `core.py` is split into
  `cli.py` (the CLI), `client.py` (`EntsogClient`), `models.py` (`Dataset`,
  `DATASETS`), `indicators.py`, `parsing.py` and `frames.py`, and
  `__version__` is defined in `pyentsog/__init__.py`. The console script
  now targets `pyentsog.cli:cli`, which also writes UTF-8 when its output is
  piped. Public imports from `pyentsog` are unchanged; `pyentsog.core` is
  gone.
- **Breaking:** Python 3.12 is now the minimum supported version (3.10
  reached end of life in October 2026); 3.10 and 3.11 users keep the last
  release that supports them. CI runs on 3.12.
- Lock refreshed; soupsieve 4.x (security fixes).
- The test fixtures are now synthetic: operator, point and EIC codes, names,
  map positions and flow values are made up; country codes, balancing-zone
  keys, dates and the field layout follow the API. They replace short extracts
  of live ENTSOG answers, which the terms do not allow to be redistributed.
- `requests_per_second` now defaults to one request per second (was two).
  `None` or `0` now means one per second instead of turning the throttle off,
  and a faster rate raises `RateLimitError` when the client is built. All
  clients in a process share one request budget.
- wrapkit is now pinned at
  [v0.3.1](https://github.com/hmorao95/wrapkit/releases/tag/v0.3.1) (was
  v0.2.10): the throttle enforces `RATE_LIMIT` as a ceiling shared by every
  client, and a 429 or 503 `Retry-After` of up to 120 s is now waited out in
  full (it was cut to 30 s).
- Contributor tooling only: `CLAUDE.md` now just points to `AGENTS.md`, which
  gains "Writing for human readers" and "Code review" sections; an
  `.editorconfig` and a pull-request template are added. The pre-commit hooks
  are pinned to commit SHAs and also validate `pyproject.toml`, check `uv.lock`
  and lint the workflows (zizmor, actionlint, check-github-workflows).

### Removed

- **Breaking:** the on-disk cache of raw answers is gone. `EntsogClient` no
  longer takes `cache_dir` or `cache_ttl_hours`, has no `cache_dir`
  attribute (its `repr` shows only `chunk_months`), and `DEFAULT_CACHE_DIR` is
  no longer exported. Every call now goes to the API; a repeated call makes
  its requests again, still paced by the one-request-per-second limit
  (wrapkit's `Throttle`). Provider terms restrict storing their content, so
  the wrapper keeps no copy of it on disk. Keep what you need with `to_csv`,
  `to_parquet`, `update_csv` or the CLI's `--out`. The old cache folder,
  `~/.cache/pyentsog`, is no longer read and can be deleted by hand.

### Fixed

- wrapkit is now pinned at
  [v0.2.10](https://github.com/hmorao95/wrapkit/releases/tag/v0.2.10) (was
  v0.2.9): a cached answer whose file time is ahead of the clock is now
  fetched again instead of being served as fresh.

### Security

- Requires wrapkit 0.5 from PyPI (was v0.3.1, installed from GitHub by tag),
  which carries wrapkit 0.4.1's security fixes. Excel output (`to_excel` and
  `--out` with `.xlsx`) stored text starting with `=` from the API as a live
  formula, which ran when the file was opened; it is now stored as text, in
  cells and headers. An unexpected CLI error printed its traceback in clear;
  it is now masked like the log and exits 1. A message logged by a child
  logger reached the console and `--log-file` without the package's
  redaction.
- The workflows pin every action to a commit SHA, check out without keeping
  the token, and run with read-only permissions unless a job needs more.
  Dependabot waits seven days before proposing a new release.

## [0.1.3] - 2026-11-18

### Fixed

- A filter given but empty was dropped, so the query ran unfiltered over all
  of Europe: `point_directions=[]`, a column of `interconnections()` with no
  keys left (only missing values), `points=""`, or an empty `operators=`,
  `zones=`, `countries=` or `adjacent_systems=` (also `--zones ";"` on the
  command line). `operational_data`, `physical_flows`, `capacities` and
  `aggregated_data` now raise `ValueError` for such a filter; `None` (or
  leaving the argument out) still means no filter.
- On Windows, a clone whose path has non-ASCII characters (such as
  `C:\Users\João\...`) left `pyentsog` unimportable when `uv sync` built the
  environment on Python 3.10 or 3.11, which read the editable install's `.pth`
  file in the ANSI code page. The development environment now defaults to
  Python 3.12 (`.python-version`), which reads it as UTF-8. CI still runs the
  checks on 3.10. The README gives workarounds for 3.10 and 3.11.

### Security

- wrapkit is now pinned at
  [v0.2.9](https://github.com/hmorao95/wrapkit/releases/tag/v0.2.9) (was
  v0.2.6), which brings these fixes:
  - Cache entries are written through a temp file created exclusively under a
    random name, owner-only on POSIX. Another account that can write the
    cache directory can no longer redirect the write to another file, and two
    writes of the same entry no longer break each other. An entry that is not
    a regular file is ignored.
  - v0.2.9's other fixes mask an API key in more log records and in the
    CLI's one-line error message. ENTSOG needs no key, so they change nothing
    here.
  - Also from v0.2.7 and v0.2.8:
    - Month bounds written `2024-6`, `06/2024`, `Jun 2024` or `2024.06` now
      cover the whole month; as an `end` they used to stop at the month's
      first day.
    - The SDMX month spelling `2024-M06` now means June 2024. It was read as
      1 January 2024, so an `end` bound kept only that day.
    - A failed TLS certificate check now fails at once. It used to be retried
      four times, about 15 s of waiting, before the same error.
    - A cache lifetime of 0 now always refetches. An entry written a moment
      earlier could still be served when its file time was a hair ahead of
      the clock.
    - `--out ./data.csv` now writes to the current directory, as a path with
      a folder should; it used to land in `outputs/data.csv`.
    - `snake` spells out accents and German letters instead of turning them
      into underscores. ENTSOG's field names are ASCII, so no column is
      renamed.

## [0.1.2] - 2026-11-04

### Fixed

- wrapkit is now pinned at v0.2.6 (was v0.2.2), which brings these fixes:
  - Codes such as `"NA"` (Namibia) stay text when the stored CSV is read back;
    they used to turn blank, so those rows were re-added as duplicates.
  - Stored numbers read back exactly, so on pandas before 3.1 unchanged values
    no longer count as revisions and rewrite the file on every run.
  - Comparing a column that goes between missing and a value no longer crashes
    the update.
  - A numeric key matches whether it reads `110` or `110.0`, so a revised row
    replaces the stored one instead of being added next to it.
  - A cache entry left half-written by a crash is fetched again instead of
    raising.

## [0.1.1] - 2026-11-03

### Changed

- `.gitignore` now also ignores LaTeX build files (`*.aux`, `*.log`,
  `*.synctex.gz`, `*.fdb_latexmk` and the like) and Jupyter checkpoints
  (`.ipynb_checkpoints/`). No change to the package.

## [0.1.0] - 2026-11-03

### Added

- `EntsogClient` for the ENTSOG Transparency Platform API: reference data
  (`operators`, `balancing_zones`, `connection_points`, `interconnections`,
  `point_directions`, `indicators`), point data (`operational_data`,
  `physical_flows`, `capacities`), zone data (`aggregated_data`), any other
  endpoint (`query`), the `to_csv`/`to_excel`/`to_parquet`/`to_json` writers,
  `new_observations` and `update_csv`.
- Ready-made `pointDirection` keys on interconnections and operator point
  directions; zone and country filters that ignore case and the zone keys'
  trailing dashes.
- Inclusive gas-day bounds (`2024`, `2024-Q2`, `2024-06`, a day) for daily and
  hourly data, a `gas_day` column and UTC timestamps; indicator names matched
  case-insensitively.
- Month-sized request chunks and paging that follows the API's raw page
  counts; "No result found" answers treated as empty; short messages for
  error answers, including the "query too heavy" page, which is not retried.
- Tidy long output (`tidy=True`) with units, and polars output
  (`as_polars=True`, `polars` extra).
- Incremental tidy CSV updates that re-fetch a look-back window and upsert on
  the dataset's keys.
- On-disk JSON cache (24 h), client-side throttle, retries with back-off.
- python-fire CLI (`entsog-api`) with one command per method, `--out` to
  CSV/Excel/Parquet/JSON, `--log-level` and `--log-file`.
- Shared plumbing from [wrapkit](https://github.com/hmorao95/wrapkit) v0.2.1
  (logging, cache, retries and throttle, tidy and polars helpers,
  incremental upserts, writers, the CLI runner).
- Network-mocked test suite with fixtures trimmed from live answers, one
  opt-in live test, Sphinx docs.

[Unreleased]: https://github.com/hmorao95/pyentsog-client/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/hmorao95/pyentsog-client/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/hmorao95/pyentsog-client/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/hmorao95/pyentsog-client/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/hmorao95/pyentsog-client/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/hmorao95/pyentsog-client/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/hmorao95/pyentsog-client/releases/tag/v0.1.0
