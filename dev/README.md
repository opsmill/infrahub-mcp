# Developer Documentation

Internal documentation for infrahub-mcp contributors. For user-facing docs, see `/docs/`.

## Quick Navigation

| I want to...                  | Go to                |
| ----------------------------- | -------------------- |
| Understand the architecture   | `knowledge/`         |
| Follow coding standards       | `guidelines/`        |
| Learn why we made a decision  | `adr/`               |
| Read the project constitution | `constitution.md`    |
| Use agent skills              | `../.agents/skills/` |

## Directory Guide

- **constitution.md**: Project principles, quality gates, governance. The authoritative reference.
- **adr/**: Architecture Decision Records. Why we chose what we chose.
- **guidelines/**: Prescriptive rules. How code should be written.
- **knowledge/**: Descriptive reference. How the system works.

Agent skills for work on this repository live at the repository root under `.agents/skills/`. They come from the speckit collection and the OpsMill speckit extension (in `.specify/extensions/opsmill/`). The repository keeps no agent commands of its own:

- To extract ADRs, knowledge and guidelines from completed specs, use the `speckit-opsmill-extract` skill.
- To open an issue, open a pull request or rebase a branch, use the OpsMill skills `opsmill-product-creating-issues`, `opsmill-product-pr` and `opsmill-product-rebase`. This repository does not keep its own copy of them.

The skills that the MCP server serves to its clients are separate: they are in `src/infrahub_mcp/skills/`, see [ADR 0014](adr/0014-agent-skills-served-by-the-server.md).

## Document Lifecycle

```text
idea → ADR or spec → knowledge/ or guidelines/
```

Mark deprecated docs clearly. Don't delete — update with pointers to replacements.

## Current Guidelines

- [Python](guidelines/python.md) - Python coding standards, FastMCP patterns, testing conventions
- [Feature completion](guidelines/feature-completion.md) - Post-implementation checklist: env-var registration, spec→ADR→archive lifecycle, pre-push CI mirror

## Current Knowledge

- [Architecture](knowledge/architecture.md) - MCP server architecture: middleware, tools, resources, auth

## Current ADRs

- [0001](adr/0001-context-nuggets-pattern.md) - Context Nuggets Pattern for Repository Organization
- [0002](adr/0002-middleware-stack-ordering.md) - Middleware Stack Ordering (17-layer, composed at startup)
- [0003](adr/0003-dual-layer-authentication.md) - Dual-Layer Authentication (ASGI + MCP middleware)
- [0004](adr/0004-tag-based-read-only-mode.md) - Tag-Based Read-Only Mode with Defense-in-Depth
- [0005](adr/0005-lazy-session-branch-creation.md) - Lazy Session Branch Creation with Collision Retry
- [0006](adr/0006-config-validation-at-boundary.md) - Configuration Validation at Boundary, Not Model
- [0007](adr/0007-per-session-branch-recovery-and-reset.md) - Per-Session Branch Recovery, Reset, and Scoping
- [0008](adr/0008-graph-traversal-over-schema-depth.md) - Graph Traversal Tools over Recursive Schema-Depth Expansion
- [0009](adr/0009-session-branch-key-without-mcp-sessions.md) - Session-Branch Key Without MCP Sessions
- [0010](adr/0010-hash-validated-schema-cache.md) - Hash-Validated Schema Cache for Passthrough Auth Modes
- [0011](adr/0011-core-module-ownership.md) - One Owner for Each Core MCP Concern
- [0012](adr/0012-mcp-tasks-for-long-operations.md) - MCP Tasks for Operations That Wait for Infrahub
- [0013](adr/0013-node-upsert-adds-peers.md) - `node_upsert` Adds Peers Without Removing the Others
- [0014](adr/0014-agent-skills-served-by-the-server.md) - Agent Skills Served by the MCP Server (proposed)
