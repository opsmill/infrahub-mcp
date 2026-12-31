# Python Coding Standards

Standards for Python code in the infrahub-mcp server. Aligned with
Constitution Principles IV (Type Safety) and VII (Simplicity).

## Language & Tooling

- **Python >= 3.13** required.
- **Package manager:** `uv` (lock file in `uv.lock`).
- **Formatter:** ruff format (line length 120; the pycodestyle `E501` check allows up to 150).
- **Linter:** ruff + pylint + yamllint.
- **Type checker:** `ty` in CI (`uv run ty check .`); mypy on `src/` in pre-commit and `invoke lint-mypy`, with the settings in `[tool.mypy]` (not strict mode).
- Configuration lives in `pyproject.toml` under `[tool.ruff]`,
  `[tool.mypy]`, and `[tool.pylint]`.

## Type Annotations

- All function parameters and return types MUST carry type hints.
- Use `str | None` (not `Optional[str]`).
- Prefer frozen dataclasses or Pydantic models for structured data.
- Avoid `Any` at public interfaces.
- `# type: ignore` MUST include a specific error code:
  `# type: ignore[attr-defined]`.
- For MCP result objects in tests, use
  `# type: ignore[attr-defined]` instead of brittle type assertions.

## Import Organization

- `known-first-party = ["infrahub_mcp"]` (configured in ruff).
- Imports at the top of every file.
- Use `from __future__ import annotations` for forward references.
- Lazy imports (`if TYPE_CHECKING:`) for heavy or circular deps.

## FastMCP Patterns

- **Sub-application mounting:** Each tool/resource/prompt module
  creates its own `FastMCP` instance, mounted onto the main server
  in `server.py`.
- **Middleware composition:** All middleware is composed via
  `configure_middleware(mcp, config)` in `middleware.py`. Never
  attach middleware in individual tool modules.
- **Lifespan context:** Shared state (`InfrahubClient`, `ServerConfig`)
  flows through `AppContext` yielded by `app_lifespan()`.
- **Tool tagging:** Write tools MUST be tagged `"write"` so
  `ReadOnlyMiddleware` can filter them. Add a new read tool to its
  `_KNOWN_READ_ONLY_TOOLS` set, or a unit test fails.
- **Tool annotations:** Read tools MUST set `read_only_hint=True`.
  Write tools MUST set `read_only_hint=False`, and also set
  `destructive_hint` (unset means true) and `idempotent_hint` (true
  only if a repeated call has no further effect). With retries
  enabled, `SafeRetryMiddleware` repeats a call after a transient
  failure if `read_only_hint` or `idempotent_hint` is true, so a wrong
  hint can make a write run twice. MCP clients can use the hints to
  decide whether to ask the user before a call.
  `tests/unit/test_tool_annotations.py` checks that the hints are set
  and that `read_only_hint` agrees with the `"write"` tag.
- **Text stored in Infrahub:** A tool that returns it MUST have
  `@returns_infrahub_content` directly under `@mcp.tool(...)`. Add any other
  tool to the exempt list in `tests/unit/test_untrusted_content.py`. The
  description of a resource ends with `UNTRUSTED_CONTENT_NOTICE`. See
  [ADR 0014](../adr/0014-infrahub-data-is-untrusted-content.md).
- **Error handling:** Raise `ToolError` for user-facing errors.
  Use `MCPError(code=..., message=...)` with standard error codes for protocol-level errors.

## Configuration

- `ServerConfig` is a frozen Pydantic `BaseSettings` model loaded
  from `INFRAHUB_MCP_*` environment variables.
- Validation happens at startup via `load_config()`.
- Use `AliasChoices` for fields that accept multiple env var names.
- Use `field_validator` for complex constraints.

## Error Handling

- Raise specific exceptions; avoid bare `except:`.
- Wrap the requests that a tool sends to Infrahub in `explain_errors()`
  (`errors.py`), or in `explain_write_errors()` (`session_branch.py`) for a
  write on the session branch, with the next step that fits the tool. Do not
  write an `except GraphQLError` block, unless the error text needs a value
  that only the tool has.
- Do not catch the other Infrahub SDK and `httpx` exceptions
  (`ServerNotReachableError`, `AuthenticationError`, `BranchNotFoundError`, …)
  to change their text: `infrahub_errors.py` holds one text for all tools and
  resources. Add a new exception to that module, not to a tool. A tool catches
  one only to say that its request may have had an effect, or how to continue,
  as `run_generator`, `node_upsert` and `get_branch_diff` do.
- Internal details MUST NOT leak in error messages to clients.

## Docstrings

- Public functions and classes MUST have docstrings.
- Keep docstrings concise — one line for simple functions, a short
  paragraph for complex ones.
- No multi-paragraph docstring blocks unless the function has
  genuinely complex behavior.

## Testing Conventions

- Tests are split into `tests/unit/`, `tests/integration/` (opt-in,
  infrahub-testcontainers) and `tests/transport/`. Unit test files are
  named after the module they test: `tests/unit/test_middleware.py`
  tests `src/infrahub_mcp/middleware.py`.
- Every test is atomic, self-contained, and targets one behavior.
- Use `@pytest.mark.parametrize` for variants.
- Use `pytest-asyncio` for async tests.
- Imports at file top; no dynamic imports inside tests.
- Happy path + key edge cases for each feature.
- Run the full suite: `uv run pytest`.

Transport smoke tests in `tests/transport/` run with the default suite and can
be selected with `uv run pytest tests/transport/`. They launch the production
CLI over stdio and loopback HTTP, replacing only the Infrahub SDK boundary.
They need permission to open local sockets, but no Docker, live Infrahub,
or credentials. Each scenario verifies server shutdown; cancellation tests
also verify that work is cleaned up and the same session remains usable.

## Quality Commands

```bash
uv sync                        # Install/update dependencies
uv run pre-commit run          # Format + lint + type check
uv run pytest                  # Full test suite
uv run invoke lint             # All linters
uv run invoke lint-ruff        # Ruff only
uv run invoke lint-mypy        # MyPy only
uv run invoke lint-pylint      # Pylint only
uv run invoke format           # Auto-format
```
