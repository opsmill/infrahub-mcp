# Infrahub MCP Server

Infrahub MCP Server connects AI assistants and IDE agents to [Infrahub](https://github.com/opsmill/infrahub) using the open [Model Context Protocol](https://modelcontextprotocol.io) standard — so agents can query, create, update, and propose changes to your infrastructure data through a consistent, audited interface. It works with any MCP-compatible client (Claude Desktop, VS Code, Cursor, CLI agents, and more) with no custom glue code required.

All writes are branch-isolated and require human approval before merging — agents never modify your default branch directly.

## Installation

```bash
pip install infrahub-mcp
# or
uv pip install infrahub-mcp
```

Docker:

```bash
docker pull registry.opsmill.io/opsmill/infrahub-mcp:latest
# or use Docker Compose:
docker compose up -d
```

## Quickstart

Point the server at your Infrahub instance via environment variables, then run it over the transport your client expects.

**stdio** (default — for Claude Desktop, VS Code, Cursor):

```bash
export INFRAHUB_ADDRESS=http://localhost:8000
export INFRAHUB_API_TOKEN=<your-token>
infrahub-mcp
```

**Streamable HTTP** (for remote clients, sidecar deployments):

```bash
infrahub-mcp --transport streamable-http --host 0.0.0.0 --port 8001
```

### Anonymous usage reporting

The server sends OpsMill anonymous reports about its version, how it runs and how many times each tool is called. Reporting is on by default: set `INFRAHUB_MCP_TELEMETRY_OPTOUT=true` in the environment of the server to turn it off. [Anonymous usage reporting](https://docs.infrahub.app/mcp/references/telemetry) lists every reported field and what is never sent.

## What you can do with it

- **Query your infrastructure data from natural language** — find devices, interfaces, IP addresses, or any kind in your schema, with attribute filtering and partial-match search.
- **Follow relationships between nodes** — `find_paths` returns the paths that connect two nodes, and `find_reachable` returns the nodes of given kinds that a node reaches, for example the interfaces and circuits connected to a device (Infrahub 1.10 or later).
- **Explore your schema without leaving the conversation** — the server exposes your catalog, per-kind attribute/filter maps, and the GraphQL SDL as MCP resources.
- **Make changes on isolated branches** — every write targets a session branch that the server creates on the first write (named `mcp/session-YYYYMMDD-<hex>` unless you set `INFRAHUB_MCP_BRANCH_PATTERN`); the default branch is never touched directly.
- **Submit changes for human review** — call `propose_changes` to open a Proposed Change for approval before merging.
- **Run Generators and follow the checks** — the agent runs a Generator on the session branch, lists what changed with `get_branch_diff`, and tells you whether the checks of the proposed change passed. With a client that supports [MCP tasks](https://modelcontextprotocol.io/extensions/tasks/overview), the agent continues to work while it waits for Infrahub.
- **Run arbitrary GraphQL** — execute any query or mutation against the Infrahub API when you need full control.

## Documentation

Full documentation, including client configuration for Cursor, VS Code, Claude Desktop, and Claude Code, is available at the [Infrahub MCP Server docs site](https://docs.infrahub.app/mcp).

- [Installation and client setup](https://docs.infrahub.app/mcp/getting-started/installation)
- [Run a Generator and wait for the checks](https://docs.infrahub.app/mcp/use-cases/generators-and-checks)
- [Docker / sidecar deployment](https://docs.infrahub.app/mcp/guides/docker-compose)
- [Authentication modes](https://docs.infrahub.app/mcp/references/authentication)
- [Configuration reference](https://docs.infrahub.app/mcp/references/configuration)
- [Methods reference — tools](https://docs.infrahub.app/mcp/references/methods)
- [Anonymous usage reporting](https://docs.infrahub.app/mcp/references/telemetry)

## About Infrahub

[Infrahub](https://github.com/opsmill/infrahub) is an open source infrastructure data management and automation platform (AGPLv3), developed by [OpsMill](https://opsmill.com). It gives infrastructure and network teams a unified, schema-driven source of truth — devices, topology, IP space, configuration — with built-in version control, Generators for automation, and native integrations with Git, Ansible, Terraform, and CI/CD pipelines.

## License

Apache 2.0 — see [LICENSE](./LICENSE.txt).
