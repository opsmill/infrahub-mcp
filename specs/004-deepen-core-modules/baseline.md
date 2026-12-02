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
