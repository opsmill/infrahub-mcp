# Infrahub MCP Server

Connects AI assistants to Infrahub over the open MCP standard, so agents can read and (optionally) change infrastructure state through a consistent, audited, human-approved interface.

## Tech Stack

- **Runtime:** Python 3.13, FastMCP, Infrahub SDK, Pydantic 2, Starlette
- **Testing:** pytest, pytest-asyncio
- **Linting:** ruff, ty (CI type checker), mypy (local and pre-commit, `src/` only), pylint, yamllint, Vale (docs prose)
- **Docs:** Docusaurus (`.mdx` in `docs/docs/`, built with pnpm), rumdl for markdown linting
- **Package Manager:** uv

## File Structure

- `src/infrahub_mcp/` — Library source code
  - `tools/` — MCP tool implementations (generators, gql, long_running, nodes, schema, session, traversal, write)
  - `resources/` — MCP resources (branches, schema)
  - `prompts/` — MCP prompt templates (the `infrahub_agent` system prompt is in `server.py`)
  - `skills/` — Agent skills that the server serves to MCP clients, in `read/` and `write/`
  - `middleware.py` — Full middleware stack (logging, caching, auth, rate limiting, audit)
  - `server.py` — FastMCP server construction and ASGI app
  - `config.py` — `ServerConfig` via pydantic-settings
  - `auth.py` — OIDC provider factory and identity helpers
  - `schema.py`, `traversal.py` — shared schema-fetching and graph-traversal logic used by the tools and resources
  - `node_data.py` — reads the attributes and relationships that `node_upsert` receives, and finds the peers
  - `mcp_tasks.py` — MCP tasks: the FastMCP extension, who can read a task, and how long a tool call waits
  - `infrahub_tasks.py`, `proposed_change_checks.py`, `branch_diff.py` — follow an Infrahub task, the checks of a proposed change, and the diff of a branch
  - `utils.py`, `constants.py` — client and session-branch helpers, shared constants
  - `_cli.py` — `infrahub-mcp` command-line entry point (`--transport`, `--host`, `--port`)
- `tests/` — Test suite: `unit/`, `integration/` (opt-in, uses infrahub-testcontainers), `transport/`
- `development/` — Dockerfile, development docker-compose and Keycloak setup for local OIDC testing
- `docs/` — User-facing documentation (Docusaurus)
- `dev/` — Internal developer documentation — see [dev/README.md](dev/README.md)
- `.agents/` — AI agent skills for work on this repository
- `.specify/` — Speckit scaffolding (templates, workflows, extensions)

## Commands

```bash
uv sync                          # Install dependencies

uv run pytest                    # Run full test suite

uv run invoke format             # Auto-format with ruff and apply lint autofixes
uv run invoke lint               # All linters (yaml -s, ruff check + format-check, mypy, ty, pylint, rumdl, vale)
uv run invoke validate           # docker-compose env vars + server.json env vars + CAPABILITIES.md freshness
uv run invoke ci                 # Full CI mirror: lint + validate + docs build + pytest. Run before pushing.
uv run invoke ci --no-docs       # Same, minus the docs website build (prints a skipped-gate banner)
uv run invoke lint-ruff          # Ruff only (mirrors CI: check + format --check --diff)
uv run invoke lint-pylint        # Pylint only
uv run invoke lint-mypy          # MyPy type checking only (src/infrahub_mcp)
uv run invoke lint-ty            # ty type checking only (whole tree, mirrors CI)
uv run invoke lint-yaml          # Yamllint strict (-s, mirrors CI)
uv run invoke lint-markdown      # rumdl on docs/ (mirrors CI's markdown-lint job)
uv run invoke lint-vale          # Vale documentation style (fails if the vale binary is absent)

uv run rumdl check docs/docs/    # Check markdown linting (CI scope is the wider docs/)
uv run rumdl fmt docs/docs/      # Auto-fix markdown formatting
uv run invoke docs               # Build the docs website (mirrors CI; needs docs/node_modules)
cd docs && pnpm install --frozen-lockfile   # Install docs deps once, as CI does
brew install vale                # Vale binary (one-time, required for invoke lint-vale and invoke ci)

uv run pre-commit run            # Ruff + rumdl on staged files, Mypy on src/
uv run pre-commit install        # Optional: run those same hooks on every commit
```

`ruff`, `mypy`, and `ty` are authoritative for Python syntax, style, and type issues. Do not eyeball Python errors — run `uv run invoke format ci` and rely on the output.

The `invoke ci` task mirrors every gate a pull request runs: the lint jobs (ruff, ty, yamllint, rumdl, Vale), the `validate-*` jobs, the docs website build, and the unit tests from `.github/workflows/ci.yml`, plus the `validate-capabilities` job from `.github/workflows/ci-mcp-discovery.yml` — a separate workflow that fires on any change under `src/infrahub_mcp/**`. It runs them unconditionally, whereas CI path-gates most jobs off `files-changed` — so `invoke ci` is stricter than CI, never looser. Two things break that symmetry: `--no-docs` drops the docs build (the run then prints a skipped-gate banner and no longer predicts CI), and CI lints the PR merged with its base while `invoke ci` only sees the working tree. A clean `invoke ci` otherwise predicts CI pass; if CI flags something it missed, treat that gap as a bug in `tasks.py` and patch the task.

## Changelog

Every pull request that changes behaviour carries a news fragment in `changelog/`. The pull-request check in `.github/workflows/changelog-check.yml` is disabled (its `pull_request` trigger is commented out since 2026-09-16), so no check enforces a fragment per pull request. The **Auto bump version** workflow (`.github/workflows/auto-bump.yml`) refuses to prepare a release when it runs from a branch other than `stable`, when the version is not a three-part PEP 440 version (such as `1.4.0`) newer than the current one, when a tag for that version already exists, or when `changelog/` holds no fragments or an empty one. `CHANGELOG.md` is assembled from those fragments by towncrier at release time, so entries never collide on a shared file.

- `uv run towncrier create -c "Fixed the thing" 42.fixed.md` — one fragment per change, named `<issue>.<type>.md`. With no issue or PR number, use a descriptive slug prefixed with `+`, e.g. `+schema-cache-ttl.added.md`.
- Types: `security`, `removed`, `deprecated`, `added`, `changed`, `fixed`, `housekeeping`. Internal and tooling work is `housekeeping`.
- `uv run towncrier build --draft --version X.Y.Z` — preview what the release will say.
- Label a PR `ci/skip-changelog` when it genuinely needs no entry (dependency bumps, typo fixes).

Every normal pull request must also carry exactly one release-intent label:
`changes/major`, `changes/minor`, or `changes/patch`. These labels alone
determine the automatic version bump. Generated `chore(release):` pull requests
are exempt because they apply, rather than introduce, that release intent.
Workflows that open any other pull request (`gh pr create`, Dependabot) must
label it `changes/patch`. The gate runs under `pull_request_target` from the base
branch, so it never runs on the pull request that changes it.

Releases are not cut by hand, and merging to `stable` does not prepare one: dispatch the **Auto bump version** workflow from Actions with `stable` selected, which opens a `chore(release): vX.Y.Z` pull request carrying the version bump and the assembled changelog. Merging that pull request tags the release and publishes it with the curated release-notes page, `docs/docs/release-notes/release-X_Y_Z.mdx` (dots in the version become underscores), as the body, falling back to the assembled changelog when that page is missing or fails to render. Never build the changelog or bump versions directly on `stable`.

## MCP Objects

Changes to MCP functionality typically span all four object types:

- **Tools** (`src/infrahub_mcp/tools/`) — write tools MUST be tagged `"write"`
- **Resources** (`src/infrahub_mcp/resources/`)
- **Prompts** (`src/infrahub_mcp/prompts/`)
- **Skills** (`src/infrahub_mcp/skills/`) — a skill that names a write tool MUST be in `write/`, any other skill in `read/`. The folder name MUST equal `name` in the frontmatter of `SKILL.md`, otherwise the server does not start ([ADR 0014](dev/adr/0014-agent-skills-served-by-the-server.md))

## Middleware

The stack is composed once at startup via `configure_middleware()` in `middleware.py`. Keep all middleware classes there; do not scatter them. Wire activation through `ServerConfig` flags. The 17-layer ordering (outermost → innermost) and rationale live in [dev/knowledge/architecture.md](dev/knowledge/architecture.md) and [dev/adr/0002-middleware-stack-ordering.md](dev/adr/0002-middleware-stack-ordering.md).

## Coding Standards

- **Python:** [dev/guidelines/python.md](dev/guidelines/python.md)
- **Architecture:** [dev/knowledge/architecture.md](dev/knowledge/architecture.md)
- **Constitution:** [dev/constitution.md](dev/constitution.md)

## Boundaries

### Always Do

- Run `uv run invoke format ci` before pushing — applies autofixes, then runs the full CI mirror (lint, markdown, docs style, repo-state validation, docs website build, tests)
- When adding a new `ServerConfig` field, land it in every location on the [config-field checklist](dev/guidelines/feature-completion.md#new-serverconfig-field) — that list is authoritative, and it marks which entries CI actually enforces (`server.json` and `docker-compose.yml`) versus which are convention only
- After implementing a feature scaffolded under `specs/`, follow the [spec lifecycle](dev/guidelines/feature-completion.md#spec-lifecycle) — extract durable decisions into `dev/adr/`, archive the spec under `specs/archive/`
- Use Infrahub SDK for all Infrahub operations (never raw HTTP)
- Tag write tools with `"write"`
- Validate configuration at startup via `ServerConfig`
- Use `ContextVar` for per-request state (never global mutable state)

### Ask First

- Adding new dependencies — the constitution requires each new dependency to be justified ([dev/constitution.md](dev/constitution.md))
- Changing authentication behavior — it decides who can read and change Infrahub data ([ADR 0003](dev/adr/0003-dual-layer-authentication.md))
- Modifying the middleware stack order — each layer relies on the layers around it running first ([ADR 0002](dev/adr/0002-middleware-stack-ordering.md))
- Schema or API contract changes — MCP clients depend on tool names, parameters and resource shapes, so a change can break them

### Never Do

- Hardcode secrets or credentials
- Force push to `stable`
- Bypass the SDK for Infrahub API calls
- Add `Any` to public interfaces without justification

## Navigation

Internal developer docs are indexed in [dev/README.md](dev/README.md): architecture in [dev/knowledge/](dev/knowledge/), how-to guides in [dev/guides/](dev/guides/), coding rules in [dev/guidelines/](dev/guidelines/), decisions in [dev/adr/](dev/adr/), project rules in [dev/constitution.md](dev/constitution.md), and agent skills in [.agents/skills/](.agents/skills/).

<!-- SPECKIT START -->
For additional context about technologies to be used, project structure,
shell commands, and other important information, read the `plan.md` of the feature in progress under `specs/<NNN-feature>/`
<!-- SPECKIT END -->
