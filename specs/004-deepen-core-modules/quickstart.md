# Quickstart: validate the core-module refactor

## Prerequisites

- `uv sync`
- Optional: Docker, for the integration tests (infrahub-testcontainers).

## After each step

```bash
uv run invoke format lint
uv run pytest tests/unit tests/transport -q
```

Expected: both commands exit with code 0.

## Checks of the success criteria

```bash
# SC-002: no module or test outside session_branch.py reads the private session state
grep -rnE "\._(session_branches|session_locks|session_lock_users|default_branch_lock|branches|locks|lock_users)\b" src tests \
  | grep -v "src/infrahub_mcp/session_branch.py"          # expect no output
grep -rn "noqa: SLF001" src/infrahub_mcp/session_branch.py   # expect no output

# SC-003: no direct reads of the Infrahub connection variables from the environment outside connection.py
grep -rnE "os\.environ(\.get)?\(?.*INFRAHUB_(ADDRESS|API_TOKEN|USERNAME|PASSWORD)" src \
  | grep -v "src/infrahub_mcp/connection.py"               # expect no output

# SC-004: the passthrough modes are never written out as an inline set
grep -rn "{AUTH_MODE_TOKEN_PASSTHROUGH, AUTH_MODE_BASIC_PASSTHROUGH}" src | grep -v constants.py   # expect no output

# SC-005: the kind-not-found text and the GraphQL document policy each exist once
grep -rn "Schema not found for kind" src                   # expect 1 hit, in errors.py
grep -rn "gql_parse(" src                                  # expect 1 hit, in errors.py

# SC-006: the filter names are built in one place
grep -rn 'f".*__value"' src                                 # expect hits only in schema.build_filter_list
```

## Scenario for the bug fix (FR-007 / SC-008)

```bash
uv run pytest tests/unit/test_connection.py -k lowercase_address -q
```

Expected: the test passes. On `stable` at 986867a the same assertion reports `"unknown"`.

## Full run before the PR

```bash
uv run pre-commit run --all-files
uv run pytest            # includes integration tests when Docker is available
uv run towncrier build --draft --version 0.0.0 | head -20
```
