# Contracts: interfaces of the deepened modules

The external MCP contract (tool, resource and prompt names, parameters and result shapes) does not change. FR-001 requires this, and the existing `tests/unit/test_tools.py` and `tests/transport/` suites check it.

This file fixes the internal interfaces that tools and tests may use. Anything not listed here is private to its module.

After the schema cache from ADR 0010 landed on `stable`, schema readers gained
a `Context` and an optional request client. ADR 0011 and the implementation
report record that integration.

## `infrahub_mcp.context`

```python
@dataclass
class AppContext:
    client: InfrahubClient | None
    config: ServerConfig
    session_branches: SessionBranches
    schema_cache: OrderedDict[str, CachedSchemaEntry]
    schema_cache_cold_failures: dict[str, float]


def get_app_context(ctx: Context) -> AppContext: ...
```

`get_app_context` raises `RuntimeError("request_context must not be None")`, as the current copies of this check do.

## `infrahub_mcp.session_branch`

```python
class SessionBranches:
    def __init__(self, max_entries: int = 1024) -> None: ...
    @property
    def cached_count(self) -> int: ...
    @property
    def lock_count(self) -> int: ...


def get_session_branch(ctx: Context) -> str | None: ...
async def resolve_session_branch(ctx: Context) -> str: ...
async def recover_after_write_error(ctx: Context, exc: GraphQLError) -> None: ...
async def reset_or_switch_session_branch(ctx: Context, branch: str | None) -> dict[str, Any]: ...
async def get_default_branch(ctx: Context) -> str: ...


def branch_name_conforms(name: str, pattern: str) -> bool: ...
def expand_branch_pattern(pattern: str, *, user_claim: str | None = None) -> str: ...
def has_placeholders(pattern: str) -> bool: ...
def assert_writable_branch(branch: str, *, default_branch: str) -> None: ...
```

How `recover_after_write_error` behaves:

- It returns without doing anything when the error does not look read-only, or when Infrahub confirms that the branch is still writable.
- Otherwise it removes the cached branch and raises a `ToolError` that tells the caller to retry. The text is the same as today.

The `reset_or_switch_session_branch` result is the same dictionary as today: `session_branch`, `previous_branch`, `created` and `action`.

## `infrahub_mcp.connection`

```python
MISSING_ADDRESS_MSG: str
MISSING_TOKEN_MSG: str
MISSING_BASIC_MSG: str


def env_get(name: str, environ: Mapping[str, str] | None = None) -> str | None: ...
def prime_env_from_dotenv(environ: MutableMapping[str, str] | None = None) -> None: ...
def infrahub_address(environ: Mapping[str, str] | None = None) -> str | None: ...
def is_passthrough(auth_mode: str) -> bool: ...


@dataclass(frozen=True)
class ConnectionSettings:
    address: str | None
    api_token: str | None
    username: str | None
    password: str | None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "ConnectionSettings": ...


def validate_startup(auth_mode: str, environ: Mapping[str, str] | None = None) -> None: ...
def create_shared_client(auth_mode: str) -> InfrahubClient | None: ...
def get_client(ctx: Context) -> InfrahubClient: ...
def resolve_client(ctx: Context, client: InfrahubClient | None) -> InfrahubClient: ...
def get_config(ctx: Context) -> ServerConfig: ...
```

When `environ` is `None`, the functions read `os.environ`.

## `infrahub_mcp.schema` (additions)

```python
async def get_peer_schemas(
    ctx: Context,
    schema: MainSchemaTypesAPI,
    branch: str | None = None,
    *,
    client: InfrahubClient | None = None,
    branch_nodes: Mapping[str, MainSchemaTypesAPI] | None = None,
) -> dict[str, MainSchemaTypesAPI]: ...
def build_filter_list(
    schema: MainSchemaTypesAPI, peer_schemas: Mapping[str, MainSchemaTypesAPI]
) -> list[dict[str, str]]: ...
async def get_filter_list(
    ctx: Context, client: InfrahubClient, schema: MainSchemaTypesAPI, branch: str | None
) -> list[dict[str, str]]: ...
```

## `infrahub_mcp.errors`

```python
def format_error(error: str | Exception, remediation: str | None = None) -> str: ...
async def raise_tool_error(ctx: Context, error: str | Exception, remediation: str | None = None) -> NoReturn: ...
async def kind_not_found(
    ctx: Context, client, kind: str, branch: str | None, *, next_step: str = DEFAULT_KIND_NEXT_STEP
) -> tuple[str, str]: ...
async def resolve_kind_schema(ctx: Context, client, kind: str, branch: str | None) -> MainSchemaTypesAPI: ...
def check_graphql_document(query: str, *, allow: Literal["query", "mutation"]) -> None: ...
```

- `format_error` returns `"<error>"`, or `"<error>\n\nRemediation: <remediation>"` when there is a remediation.
- `raise_tool_error` sends `ctx.error(<error>)` to the client and raises `ToolError(format_error(...))`.
- `kind_not_found` returns the pair `("Schema not found for kind: <kind>.", "Valid kinds: ...\n<next_step>")`.
  - The tools pass the pair to `raise_tool_error`, so their text and their client log notification stay the same as today.
  - The schema resource raises `ResourceError(format_error(*pair))` with `next_step="Read infrahub://schema to list valid kind names."`.
