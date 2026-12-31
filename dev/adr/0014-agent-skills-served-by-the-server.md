# 14. Agent Skills Served by the MCP Server

**Status:** Proposed
**Date:** 2026-12-29
**Author:** Claude Code. A maintainer decided that skills are off by default, and that the skill `infrahub-analyzing-data` of opsmill/infrahub-skills is narrowed to compliance, drift and report work. No maintainer has approved the other decisions yet.

## Context

An agent that connects to the server receives the names and descriptions of the tools, but not the steps of a workflow that takes several tool calls. Those steps are in four prompts, and an agent receives a prompt only when the user selects it.

With the [MCP Skills extension](https://modelcontextprotocol.io/extensions/skills/overview), a server can provide skills next to its tools. A skill is a folder with a `SKILL.md` file. The client receives the name and the description of each skill, and loads the text when the skill matches the user's request.

[Issue #262](https://github.com/opsmill/infrahub-mcp/issues/262) asks which workflows the server provides as skills, and how they relate to the skills that OpsMill publishes in [opsmill/infrahub-skills](https://github.com/opsmill/infrahub-skills). The FastMCP behavior in this record was tested on 29 December 2026: the registration of skills with every release from 4.1.0 to 4.2.12, and the other statements with 4.2.11.

## Decision

### Skills are off by default

An operator turns skills on with `INFRAHUB_MCP_SKILLS_ENABLED`. The reason is the effect on clients that do not support skills. Each skill adds two entries to `resources/list`: `SKILL.md`, and `_manifest`, which lists the files of the skill. Every connected client receives them: seven entries instead of three in write mode, and five in read-only mode.

When skills are off, the server does not advertise the extension, and `resources/list` does not change.

If a later release turns skills on by default, the server can leave the skill files out of `resources/list`: in a test, `skills/list`, `skills/get` and reading a file still worked. A client with a protocol revision before 2026-07-28 then has no way to discover the skill files.

### Two skills

- `answer-infra-question` contains the steps to answer a question about infrastructure data.
- `make-infra-change` contains the steps to make a change on the session branch, verify it, open a proposed change and report the result of its checks.

The `explore_schema` prompt has no skill, because its steps add little to the description of the `get_schema` tool.

### Boundary with opsmill/infrahub-skills

A skill ships with the server when every step is a call to this server's tools or a read of its resources. It belongs in opsmill/infrahub-skills when any step needs a repository file, `infrahubctl`, the SDK or another system.

Neither of the two repositories loads or copies the skill files of the other.

The rule gives no clear answer for three skills of opsmill/infrahub-skills:

- `infrahub-analyzing-data`: every step uses this server, so the rule places it here, but it is published in opsmill/infrahub-skills. It also explains how to analyze data, for example how to write a compliance report or when to write a check instead. A maintainer decided to narrow its scope, as described below this list.
- `infrahub-teaching-concepts`: it can work with an instance through this server, with an instance through `infrahubctl`, or without an instance. It writes a progress file, so the rule keeps it in opsmill/infrahub-skills.
- `infrahub-common`: it holds references for the other skills and is not a workflow. One of its rules describes how this server isolates writes.

On 31 December 2026, a maintainer decided to narrow `infrahub-analyzing-data` to compliance, drift and report work, because a user who has both skills gets two skills for one question. The change is [commit fcd4063](https://github.com/opsmill/infrahub-skills/commit/fcd40639c28c97c8f7e07e4aeda6b9f74122dc60) in opsmill/infrahub-skills. On that date it was on a branch, not merged and not released. With this change:

- The skill covers compliance with a policy, drift from a design, gaps in the data, and reports that combine several kinds.
- For a question that only looks up data, the description of the skill sends the agent to `answer-infra-question` when that skill is available. Otherwise `infrahub-analyzing-data` still answers the question, because the skills of this server are off by default and not every client can load skills from a server.

Until the change is released, the description of the published skill still covers "querying infrastructure data", which is the same request as for `answer-infra-question`. Once the change is released, the description of `infrahub-analyzing-data` names `answer-infra-question`, so a new name for that skill also needs a change in opsmill/infrahub-skills.

The change leaves two things as they are:

- The tool reference of the skill still contains the steps to write to a branch and open a proposed change, which overlap with `make-infra-change`. The description of the skill does not mention these steps.
- The skill still describes version 1.1.7 of the server.

### Two folders, `read/` and `write/`

A skill that names a write tool is in `src/infrahub_mcp/skills/write/`. Every other skill is in `read/`. Each folder has its own sub-server. Two mechanisms protect the skills in `write/`:

- In read-only mode, the server does not mount the `write/` sub-server.
- The `WriteTag` transform adds the `"write"` tag to every file in the folder. `AuthMiddleware` checks this tag, so an OIDC caller without the write scopes does not receive the skill, whichever request the client sends.

The transform applies to the whole folder, so a skill that is added later has the same protection without a change to the code.

### The four prompts stay

A client without skill support has no other access to the workflows.

### The skill files are static

The server serves the files as they are in the repository. The Skills extension requires a client that stores the approval of a skill to ask the user again when any file of the skill changes. The files therefore hold no server version and no date, because these would change in every release.

### Skills need FastMCP 4.2.2 or later

The server already requires FastMCP 4.2.11 or later, for MCP tasks ([ADR 0012](0012-mcp-tasks-for-long-operations.md)). If that requirement is ever lowered, skills still need 4.2.2. It is the first release whose `skills/list` includes the skills of a server with transforms. Read-only mode adds a transform to the server, and `write/` needs one for its tag. Earlier releases do not work in read-only mode:

- 4.1.0 and 4.1.1 have no skills module.
- 4.1.2 to 4.1.8 raise an error.
- 4.2.0 and 4.2.1 raise no error, but `skills/list` returns no skills.

### Not included

- Skills that an operator adds to a deployed server.
- Server instructions, which are the subject of [issue #191](https://github.com/opsmill/infrahub-mcp/issues/191). Skills do not replace them: the Claude Agent SDK and `claude -p`, for example, do not load skills from a server.

## Consequences

### Positive

- In a client that supports skills, an agent can load the steps of a workflow without a prompt that the user selects first.
- A user installs nothing besides the server, and the skills describe the tools of the release that the user runs. Unit tests fail when a skill names a tool, a parameter or a result field that the server does not have, or contains a GraphQL example that the server refuses.

### Negative

- The text of each workflow exists twice, as a prompt and as a skill, so a correction must be made in both. This decision does not change the prompts, which have gaps that the skills correct:
  - `answer_infra_question` does not say that `get_nodes` returns 50 nodes by default, so an agent can report a partial list as complete.
  - `answer_infra_question` tells the agent to read the schema resource when the user names a branch, but this resource only describes the default branch.
  - `make_infra_change` reads the changed nodes back without `include_attributes`, so the agent receives display labels. It receives the changed values only if it also calls `get_branch_diff`, which the prompt names to list the changed nodes.
  - `make_infra_change` tells the agent to remove a peer with `mutate_graphql`, but not that an update mutation replaces all the peers of a relationship with cardinality "many".
  - `make_infra_change` asks for a confirmation before a deletion, but does not say that Infrahub can also delete peers of the node, or that a generator deletes the nodes that it created earlier and no longer creates.
  - `make_infra_change` says that the default branch is never modified directly. This is not true for a branch-agnostic kind, whose changes apply on every branch at once.
- After a release that changes a skill, a client can ask its users to approve the skill again.
- A skill folder that is not valid stops the server from starting, even when skills are off.

### Neutral

- In the passthrough modes, a caller without a credential receives the names and descriptions of the skills, but not their text. The same caller receives the full text of the prompts.

## Alternatives Considered

### Other ways to withhold the write skill

An alternative withholds the write skill only when no route returns it: `skills/list`, `skills/get`, `resources/list` and `resources/read`.

| Alternative | Withheld in read-only mode | Withheld from an OIDC caller without the write scope | Reason for the rejection |
| --- | --- | --- | --- |
| One folder without tags | No | No | The skill has no protection |
| `tags` in the frontmatter of `SKILL.md` | No | Not tested | FastMCP ignores these tags |
| `disable()` with the name of `SKILL.md` | No, a client can still list and read `_manifest` | Not tested | The client learns that the skill exists and which files it has |
| `disable()` with the names of all files and `_manifest` | Yes | Not tested | A file that is added later stays available until its name is added to the list |
| `disable()` on the skills provider | Yes | Not tested | The other skills disappear from `skills/list` too |
| Two folders without a tag, and only `read/` in read-only mode | Yes | No | It does not cover the OIDC scopes |
| One folder, and a transform on a sub-server that tags the write skills by name | Yes | Yes | A write skill that is added later has no protection until its name is added |
| The same transform on the main server, added after `disable()` | No | Not tested | The protection depends on the order of two lines in `server.py` |
| A subclass of `SkillsDirectoryProvider` that adds the tag | Yes | Yes | It overrides private methods of FastMCP |
| A provider that selects the skills for each request with `load_skills()` | Yes | Yes | It checks the mode and the scopes a second time, next to `AuthMiddleware` |

### Publish the workflows only in opsmill/infrahub-skills

The [Claude Code documentation](https://code.claude.com/docs/en/mcp#use-skills-from-mcp-servers) recommends a plugin for a skill that is the same for every user. The specification of the Skills extension says that skills are useful to ship the instructions for a server together with the server.

Rejected because the user would install a second package, with a version that does not follow the server. `infrahub-analyzing-data` shows the effect: it describes version 1.1.7 of the server, and its example to read a node by ID uses a filter that `get_nodes` refuses.

### Render the text of a skill when the server starts

FastMCP supports this, and the text could then name the access mode of the server. Rejected because the two folders already give each access mode the correct skills.

## Open Points

- Whether `get_schema` returns which relationships delete their peers, and what is branch-agnostic. The schema of Infrahub contains both, but no tool or resource of this server returns them. `make-infra-change` therefore tells the agent to warn the user before every deletion, and not to say that nothing changes before the merge.
- The skills were not run against an Infrahub instance, and no MCP client such as Claude Code has loaded them. The tests use the FastMCP client. The statements about Infrahub, such as the maximum of 500 entries for `find_reachable`, come from its source code at [commit 14da002](https://github.com/opsmill/infrahub/commit/14da002dc4cf545a2c2a00a819e7131ad613df2e). No test finds a later change in Infrahub.

## References

- [ADR 0004](0004-tag-based-read-only-mode.md) for the `"write"` tag and read-only mode
- [ADR 0012](0012-mcp-tasks-for-long-operations.md) and [ADR 0013](0013-node-upsert-adds-peers.md) for the tools that `make-infra-change` uses to wait for the checks and to set relationships
- [Specification of the Skills extension](https://github.com/modelcontextprotocol/ext-skills/blob/1556add/specification/beta/skills.mdx)
- Implementation: `src/infrahub_mcp/skills/skills.py`, `src/infrahub_mcp/server.py`
- Tests: `tests/unit/test_skills.py`
