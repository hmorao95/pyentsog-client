# Agent guide

Instructions for AI coding agents working in this repository. Human contributors
may find it useful too.

## What this is

`pyentsog-client` is a small, typed Python wrapper for the ENTSOG Transparency
Platform API (`transparency.entsog.eu/api/v1`, keyless JSON): European gas
transmission data by point and operator (physical flows, nominations,
allocations, capacities, interruptions, gas quality), daily flows by balancing
zone, and the reference lists of operators, points, zones and
interconnections. The import package is `pyentsog` (like `entsoe-api` and
`pyentsoe`). It mirrors the design of
[`eia-api`](https://github.com/hmorao95/eia-api): one client class
(`EntsogClient`), typed pandas DataFrames with an opt-in tidy shape and polars
output, automatic chunking and paging, CSV/Excel/Parquet/JSON export,
incremental CSV updates and a python-fire CLI.

Layout:

- `src/pyentsog/`: the package.
  - `__init__.py` re-exports the public names and defines `__version__`;
    `__main__.py` enables `python -m pyentsog`.
  - `cli.py`: the python-fire CLI (`_Cli`, `main()`) and `cli()`, the
    console-script target.
  - `client.py`: `EntsogClient`, `BASE_URL`, `RATE_LIMIT`; the only module
    that makes HTTP requests.
  - `models.py`: the `Dataset` record, `DATASETS` and `PeriodType`.
  - `indicators.py`: `INDICATORS`, `CAPACITY_INDICATORS`, `ZONE_INDICATORS`
    and the spelling map.
  - `parsing.py`: field-name casing, filter values, gas days and month
    chunks, rows and page sizes of an answer.
  - `incremental.py`: what a stored CSV holds against what `update_csv` is
    asked for, so added filter values get their history and a file that would
    end up mixed is refused.
  - `frames.py`: the reference-list columns, `pointDirection` keys, the
    typed time-series frame and its tidy shape.
- `tests/`: network-mocked pytest suite: one `test_<module>.py` per module,
  the fake ENTSOG service and fake session in `fakes.py`, shared fixtures in
  `conftest.py`, and one test marked `live` in `test_live.py`.
  `tests/fixtures/` holds small synthetic answers in the live API's shape
  (see `tests/fixtures/NOTICE.md`).
- `docs/`: Sphinx site (the Docs workflow builds it; Pages deploys only once
  the repo is public).
- `outputs/`: default destination for CLI extracts (contents gitignored).

Shared plumbing comes from [`wrapkit`](https://github.com/hmorao95/wrapkit),
required from PyPI as `wrapkit>=0.11,<0.12` in `pyproject.toml`: the client base class
(`wrapkit.client.BaseClient`: the session, `close` and `with`, the User-Agent,
the timeout, the throttle and the retries), the package logger, the CLI log
handlers and the `main()` runner, period parsing, the tidy
frame and polars conversion, the incremental helpers (`read_existing`,
`select_new`, `upsert`), the file writer and the Fire helpers. Fix shared bugs
there, release a new version, then raise the pin here.

What stays here: the indicator lists and their spellings, the two datasets
(`DATASETS`: endpoints, tidy dims and upsert keys), the snake_case conversion
of ENTSOG's field names (`_snake`: its fixes and lower-case-first acronyms such
as `tSOCountry`, then wrapkit's `snake(..., acronyms=True)`), gas-day bounds
and month chunks, paging on the raw page counts, the "No result found" and
error-page handling, the reference-data column lists and filters, the tidy
mapping (`_to_tidy`) and the CLI commands.

`EntsogClient` declares its settings as `BaseClient` class attributes
(`RATE_LIMIT` under the `transparency.entsog.eu` throttle key, the retry
statuses 429/502/503/504 with a 2 s back-off, `force_user_agent = False` so a
caller's session keeps its own User-Agent) and overrides two documented hooks:
`_check` (the short error messages; "No result found" passes) and
`_repr_fields` (`repr` shows `chunk_months`). The client never passes a
`cache_dir`, so wrapkit's opt-in cache stays off.

## Setup

```bash
uv sync
uv run pyentsog-client --help
```

No API key is needed.

## Quality gate (must pass before every commit)

CI runs exactly these; run them locally first:

```bash
uv run ruff check .
uv run ruff format --check .
uv run codespell src tests README.md CHANGELOG.md
uv run deptry src
uv run interrogate -c pyproject.toml src tests         # docstring coverage >= 95%
uv run mypy                                             # strict
uv run ty check
uv run pytest                                           # also checks pyproject == CITATION
uv run --group docs sphinx-build -W --keep-going -b html docs docs/_build/html
```

`uv run pytest` also enforces test coverage >= 95% (`fail_under` in
`[tool.coverage.report]`). CI runs the checks and the docs build on Python
3.12, the supported floor.

`uv run pytest -m live` runs one smoke test against the real API; CI does not.

Do not weaken the gate to make it pass. Fix the code, or if a rule is genuinely
wrong for a case, add a narrowly-scoped ignore with a comment explaining why.

`.python-version` pins the local environment to Python 3.12, the supported
floor; CI sets `UV_PYTHON` to the same version for the job.

`uvx pre-commit run --all-files` runs the hooks in `.pre-commit-config.yaml`
(install them once with `uvx pre-commit install`). Besides ruff, codespell,
mypy and ty they validate `pyproject.toml` (validate-pyproject), check that
`uv.lock` matches it (uv-lock) and lint the workflows (zizmor, actionlint,
check-github-workflows). mypy and ty run through `uv run` at the locked
versions; every other hook is pinned to a commit SHA. Update them with
`uvx pre-commit autoupdate --freeze`, then set ruff and codespell back to the
versions in `uv.lock` if it moved them past those.

## The API, as found

- Answers are `{"meta": {...}, "<endpoint>": [rows]}`; without `limit` only
  100 rows come back. A query matching nothing is an HTTP 404 with
  `{"message": "No result found"}`: `_request` returns `None`.
- `limit`/`offset` page over rows *before* the server drops some, so a page
  can be short although more follow. `meta.total` is that raw page count;
  `_rows` stops when it falls short of `limit`.
- Daily `to` is inclusive, hourly `to` exclusive (both in gas days, 06:00
  CET). `_series` sends one day more for hourly data and cuts rows outside
  the asked gas days. The `timezone` parameter is not sent (only `WET` works
  reliably; `UTC` is ignored).
- Daily queries return every record in force on the asked days. Capacities hold
  for up to decades and still say `periodType` `day`; `_to_tidy` repeats them
  for each asked gas day, the default frame keeps one row per record. The
  parameter `periodize=1` would make ENTSOG send every day of the whole period.
- Not every operator starts its gas day at 06:00: Romania and Finland are at
  05:00 in parts of 2021 to 2023 and of 2025, on days that differ from point to
  point, France at 07:00 or 08:00, and a few records start at midnight.
  `_gas_day` keeps the date written in `periodFrom`; only a single day that
  starts at midnight counts to the day before, as in the record's `id`.
- Heavy queries get an HTML "500 Internal Server Error" page asking for
  narrower queries (under 5 seconds, `pointDirection`, short ranges, no
  concurrency). 500 is not in the retry statuses on purpose.
- Parameter values are case-sensitive (`Firm Booked` works, `Firm booked`
  does not); `_indicator` fixes the case of known indicators.
- Gas days older than about five years are archived: a request that starts among
  them gets a 404 with "archived on a rolling basis" (`_ArchivedError`). On 26
  December 2026, 1 January 2021 was still served and 31 December 2020 refused,
  which fits a cut by calendar year; the exact rule is unknown.
- Unknown endpoints answer 400 JSON (`title`, `detail`); unknown parameters
  are treated as filters on a missing field and return nothing.

Keep live exploration small and polite: a few filtered requests, one at a
time.

## Conventions

- **Docstrings**: Google style with typed `Args:` / `Returns:` / `Raises:`;
  `interrogate` and the ruff `D`/`DOC` rules enforce this.
- **Typing**: `mypy --strict` and `ty` must pass; annotate everything.
- **Exceptions**: assign the message to a `msg` variable, then `raise` (ruff `EM`).
- **HTTP**: every request goes through the single `EntsogClient._request`
  choke point, which sends it with `BaseClient._send` (throttle, retries,
  the DEBUG request line, `_check`'s error messages). Tests mock
  that method (or put a fake session underneath); never hit the network in the
  default test run.
- **No cache**: the client keeps no disk cache of API answers (owner
  decision, 2026-12-05: provider terms restrict storing their content), so
  every call asks the API. Do not add one back; exports the user asks for
  (`to_csv`, `update_csv` and the like) are fine.
- **Imports**: this package never imports fire directly; wrapkit's CLI helpers
  import it lazily.

## Tests

- Feed the fake ENTSOG service in `tests/fakes.py`
  (`FakeEntsog.request`, which applies the endpoints' filters, gas-day date
  semantics and paging to the fixtures) by monkeypatching
  `EntsogClient._request` (the `client` fixture in `tests/conftest.py`), or
  pass a `FakeSession`.
- New fixtures: synthetic only. ENTSOG's terms allow downloading, storing and
  using its data, not redistributing it, so never commit live answers. Copy a
  live answer's shape, replace operator, point and EIC codes, names and values
  with made-up ones, and keep it small.
- CLI tests drive fire directly: `fire.Fire(entsog_cli._Cli, command=[...])`,
  or use the `cli` fixture.
- Add tests for every new behavior; keep coverage healthy.

## Writing for human readers

- Code comments, docstrings, docs, changelog entries, commit messages and PR
  descriptions are read later by someone who was not in the session that
  produced them. Write them for that reader.
- Describe the final code and facts you checked. Lead with the behaviour a
  user sees, or the problem being fixed, before the implementation, and spell
  functions, files and parameters exactly as the code does.
- Leave out abandoned approaches, intermediate edits, the tools and local
  commands used, branch or draft status and the session's history, unless the
  reader needs them.
- A PR description says what changed and why. It does not repeat the checks CI
  runs; it does mention what CI cannot show, such as a run against the live
  API or a decision about the source's data terms.
- Keep useful existing comments; change them only when the change makes them
  wrong.
- Before finishing, reread every text you changed as a reader with none of the
  session's context.

## Code review

- Review thoroughly: report bugs, regressions, missing or weak tests, unclear
  code, needless complexity and departures from this guide.
- Number the findings, order them from most to least severe, give the file and
  line of each and say whether it blocks the merge.
- Review the change itself: leave pre-existing problems in untouched code out
  of it, and do not hold human authors to rules meant only for agents (such as
  committing as the repo owner).

## Git and releases

- Work on a branch (`feature/…`, `fix/…`, `chore/…`), open a PR, and squash-merge
  once CI is green.
- **Commit as the repo owner.** Do not skip hooks or bypass signing.
- **Releasing** (SemVer): move the `[Unreleased]` changelog items under a new
  version; bump the version in `pyproject.toml`, `CITATION.cff`, the README
  citation, `__version__` in `src/pyentsog/__init__.py` and `uv.lock`
  (`uv lock`); commit, push, wait for CI; then
  `git tag -a vX.Y.Z` and `gh release create vX.Y.Z`.
- Releases are GitHub releases only: the package is not on PyPI, so a GitHub
  release does **not** publish anywhere.
  `.github/workflows/publish.yml` runs only by hand.
