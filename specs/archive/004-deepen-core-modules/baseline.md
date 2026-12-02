# Baseline before the core-module refactor (T001)

Recorded on 2026-12-02 at commit `1a7f7d9` on branch `feat/deepen-core-modules`, with Python 3.13.5. Later phases (T034) compare their results with these numbers.

## Commands

```bash
uv sync
uv run invoke lint
uv run pytest tests/unit tests/transport -q
```

## Dependency sync

`uv sync` resolved 157 packages and installed nothing new (151 packages checked).

## Lint result

`uv run invoke lint` exited with code 0. Every linter passed:

- yamllint: no findings.
- ruff: `All checks passed!`
- mypy: `Success: no issues found in 23 source files`
- pylint: `Your code has been rated at 10.00/10 (previous run: 10.00/10, +0.00)`

pylint also printed this warning, which comes from the shell environment and is not a lint finding:

```text
ReporterWarning: Both NO_COLOR and FORCE_COLOR are set! (disabling colors)
```

## Test result

`uv run pytest tests/unit tests/transport -q` exited with code 0:

```text
484 passed, 19 skipped in 37.76s
```

| Outcome | Count |
| ------- | ----- |
| Passed  | 484   |
| Failed  | 0     |
| Skipped | 19    |

## Pre-existing failures and skips

There are no failing tests.

All 19 skipped tests are in `tests/unit/test_tools.py`. Each one is skipped with this reason:

```text
Requires a live Infrahub instance; set INFRAHUB_ADDRESS to run.
```

## Final checks after the refactor (T034)

Recorded on 2026-12-02 on branch `feat/deepen-core-modules`, after the T032, T033 and T035 changes and before their commit. Docker was running, so the integration tests ran.

### Checks of the success criteria

Every grep in `quickstart.md` returned the expected result:

- SC-002: no module or test outside `session_branch.py` reads the private session state, and `session_branch.py` has no `noqa: SLF001`.
- SC-003: no module outside `connection.py` reads the Infrahub connection variables from `os.environ`.
- SC-004: no module outside `constants.py` writes the passthrough modes as an inline set.
- SC-005: `Schema not found for kind` has 1 hit, in `errors.py`. `gql_parse(` has 1 hit, in `errors.py`.
- SC-006: the `__value` filter names are built only in `schema.build_filter_list` (2 hits, in `schema.py`).

### Test results

| Command | Time (UTC) | Result |
| ------- | ---------- | ------ |
| `uv run pytest tests/unit tests/transport -q` | 2026-12-02T10:09:00Z | `540 passed, 19 skipped in 33.16s` |
| `uv run pytest -q` | 2026-12-02T10:06:30Z | `545 passed, 23 skipped, 12 deselected in 36.18s` |
| `uv run pytest -m integration -q` | 2026-12-02T10:07:13Z | `12 passed, 568 deselected, 5 warnings in 103.52s (0:01:43)` |

Compared with T001 (`484 passed, 19 skipped`), the unit and transport run has 56 more passing tests. They are the tests that the earlier phases of this feature added. No test fails, and the same 19 tests in `tests/unit/test_tools.py` are skipped for the same reason.

`uv run pytest` excludes the `integration` marker by default (`addopts` in `pyproject.toml`), so the 12 integration tests ran in a separate `-m integration` run against an Infrahub container. The 4 extra skips in the default run are in `tests/integration/test_live_session_branch.py`, which needs `INFRAHUB_ADDRESS` and `INFRAHUB_API_TOKEN` for a live Infrahub instance.

### Lint result

`uv run pre-commit run --all-files` exited with code 1. The hooks `ruff format` and `mypy` passed. The hooks `ruff check` and `rumdl` failed, but only on files that this feature does not change:

- `ruff check`: 2 errors in `.specify/extensions/opsmill/scripts/python/route_codex.py`.
- `rumdl`: findings in `.agents/`, `.specify/` and in spec files under `specs/`, including spec files of this feature that earlier phases wrote. There are no findings in `dev/` or `changelog/`.

`uv run ruff check src tests` reports `All checks passed!`, and `uv run rumdl check dev/ changelog/` reports no issues.

### Changelog fragments

`uv run towncrier build --draft --version 0.0.0` renders both new fragments, under "Fixed" and "Housekeeping".
