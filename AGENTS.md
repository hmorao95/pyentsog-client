# Agent guide

Instructions for AI coding agents working in this repository. Human contributors
may find it useful too.

## What this is

`entsog-api` is a small, typed Python wrapper for the ENTSOG Transparency
Platform API (`transparency.entsog.eu/api/v1`, keyless JSON): European gas
transmission data by point and operator (physical flows, nominations,
allocations, capacities, interruptions, gas quality), daily flows by balancing
zone, and the reference lists of operators, points, zones and
interconnections. The import package is `pyentsog` (like `entsoe-api` and
`pyentsoe`). It mirrors the design of
[`eia-api`](https://github.com/hmorao95/eia-api): one client class
(`EntsogClient`), typed pandas DataFrames with an opt-in tidy shape and polars
output, automatic chunking and paging, CSV/Excel/Parquet/JSON export,
incremental CSV updates, an on-disk cache and a python-fire CLI.

Layout:

- `src/pyentsog/`: the package (`core.py` is the whole implementation;
  `__init__.py` re-exports; `__main__.py` enables `python -m`).
- `tests/`: network-mocked pytest suite, plus one test marked `live`;
  `tests/fixtures/` holds small synthetic answers in the live API's shape
  (see `tests/fixtures/NOTICE.md`).
- `docs/`: Sphinx site (the Docs workflow builds it; Pages deploys only once
  the repo is public).
- `outputs/`: default destination for CLI extracts (contents gitignored).

Shared plumbing comes from [`wrapkit`](https://github.com/hmorao95/wrapkit),
pinned by git tag in `pyproject.toml`: the package logger, the CLI log
handlers and the `main()` runner, the `DEFAULT_CACHE_DIR` sentinel and the
disk cache, retries and the throttle, the User-Agent, period parsing, the tidy
frame and polars conversion, the incremental helpers (`read_existing`,
`select_new`, `upsert`), the file writer and the Fire helpers. Fix shared bugs
there, release a tag, then bump the pin here.

What stays here: the indicator lists and their spellings, the two datasets
(`DATASETS`: endpoints, tidy dims and upsert keys), the snake_case conversion
of ENTSOG's field names (`_snake`: its fixes and lower-case-first acronyms such
as `tSOCountry`, then wrapkit's `snake(..., acronyms=True)`), gas-day bounds
and month chunks, paging on the raw page counts, the "No result found" and
error-page handling, the reference-data column lists and filters, the tidy
mapping (`_to_tidy`) and the CLI commands.

## Setup

```bash
uv sync
uv run entsog-api --help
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
`[tool.coverage.report]`). CI runs the checks on Python 3.10 and the docs
build on 3.12.

`uv run pytest -m live` runs one smoke test against the real API; CI does not.

Do not weaken the gate to make it pass. Fix the code, or if a rule is genuinely
wrong for a case, add a narrowly-scoped ignore with a comment explaining why.

`.python-version` pins the local environment to Python 3.12, the oldest version
that reads `.pth` files as UTF-8. On Windows, 3.10 and 3.11 read them in the
ANSI code page, so the editable install breaks when the clone's path has
non-ASCII characters and `import pyentsog` fails. The supported floor is still
3.10: CI runs the checks there by setting `UV_PYTHON` for the job. Keep that
variable. A `--python` flag on `uv sync` alone does not hold, because the next
`uv run` reads `.python-version` and rebuilds `.venv` on 3.12.

To test 3.10 or 3.11 locally, use a separate environment with `src` on the
path, e.g.
`UV_PROJECT_ENVIRONMENT=$LOCALAPPDATA/Temp/entsog-api310 PYTHONPATH=src uv run -p 3.10 pytest`.

## The API, as found

- Answers are `{"meta": {...}, "<endpoint>": [rows]}`; without `limit` only
  100 rows come back. A query matching nothing is an HTTP 404 with
  `{"message": "No result found"}`: `_request` returns (and caches) `None`.
- `limit`/`offset` page over rows *before* the server drops some, so a page
  can be short although more follow. `meta.total` is that raw page count;
  `_rows` stops when it falls short of `limit`.
- Daily `to` is inclusive, hourly `to` exclusive (both in gas days, 06:00
  CET). `_series` sends one day more for hourly data and cuts rows outside
  the asked gas days. The `timezone` parameter is not sent (only `WET` works
  reliably; `UTC` is ignored).
- Heavy queries get an HTML "500 Internal Server Error" page asking for
  narrower queries (under 5 seconds, `pointDirection`, short ranges, no
  concurrency). 500 is not in the retry statuses on purpose.
- Parameter values are case-sensitive (`Firm Booked` works, `Firm booked`
  does not); `_indicator` fixes the case of known indicators.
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
  choke point, which handles caching, retries and error messages. Tests mock
  that method (or put a fake session underneath); never hit the network in the
  default test run.
- **Cache**: `cache_dir` defaults to the `DEFAULT_CACHE_DIR` sentinel, which
  the constructor resolves to `~/.cache/pyentsog`; `cache_dir=None` (or `""`)
  means no on-disk cache. Never resolve the home directory at import.
- **Imports**: this package never imports fire directly; wrapkit's CLI helpers
  import it lazily.

## Tests

- `tests/conftest.py` points `Path.home` at a temporary directory for every
  test (autouse `fake_home`), so no test touches the real `~/.cache`.
- Feed the fake ENTSOG service in `tests/test_pyentsog.py`
  (`FakeEntsog.request`, which applies the endpoints' filters, gas-day date
  semantics and paging to the fixtures) by monkeypatching
  `EntsogClient._request` (the `client` fixture), or pass a `FakeSession`.
- New fixtures: synthetic only. ENTSOG's terms allow downloading, storing and
  using its data, not redistributing it, so never commit live answers. Copy a
  live answer's shape, replace operator, point and EIC codes, names and values
  with made-up ones, and keep it small.
- CLI tests drive fire directly: `fire.Fire(core._Cli, command=[...])`.
- Add tests for every new behavior; keep coverage healthy.

## Git and releases

- Work on a branch (`feature/…`, `fix/…`, `chore/…`), open a PR, and squash-merge
  once CI is green.
- **Commit as the repo owner.** Do not skip hooks or bypass signing.
- **Releasing** (SemVer): move the `[Unreleased]` changelog items under a new
  version; bump the version in `pyproject.toml`, `CITATION.cff`, the README
  citation and `uv.lock` (`uv lock`); commit, push, wait for CI; then
  `git tag -a vX.Y.Z` and `gh release create vX.Y.Z`.
- Releases are GitHub releases only: the package is not on PyPI (it depends on
  wrapkit by git tag), so a GitHub release does **not** publish anywhere.
  `.github/workflows/publish.yml` runs only by hand.
