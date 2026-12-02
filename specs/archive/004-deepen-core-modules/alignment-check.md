# Spec/Ask Alignment Check

## Source

The source is the inline request passed to `speckit-opsmill-prep`. It contains "for 1, 2, 3 and 4 in this order" and the detailed description of candidates 1 to 4 from the architecture review of `stable` at 986867a. There is no URL.

## Verdict

⚠️ MINOR DRIFT (proceeding)

## Findings

| Severity | Category | Request reference | Spec reference | Description |
| --- | --- | --- | --- | --- |
| Minor | changed | Item 1: move `sanitize_user_for_branch` from `auth.py` into the session branch module | Spec FR-003, research R2, task T006 | `sanitize_user_for_branch` stays in `auth.py`. Its only caller is `get_user_from_token`, which builds the caller identity, not a branch rule. Moving it would make `auth` import `session_branch`. `assert_writable_branch` moves as the request asks. |
| Minor | changed | Item 4: "Avoid double logging" | Spec FR-013, research R8 | Reading the code showed that the two calls write to different channels. `ctx.error` sends an MCP log notification to the client, and the middleware writes the server log. The spec keeps both and requires one server log record, so the client keeps the notifications it gets today (non-goal: no change to client-visible behaviour). |
| Minor | added | Item 1: `propose_changes` uses the shared default-branch lookup | Spec Assumptions | The spec adds a consequence of this requirement: an observed Infrahub default branch is cached for the server's lifetime. An unconfirmed `main` fallback is not cached, so a later lookup retries. This follows from the request and is not new scope. |
| None | — | All other items: session branch module, connection module, lowercase-address bug, passthrough constant, one filter function with concurrent peer fetch, error mapping module, resource hint, isError split, non-goals and the order 1→2→3→4 | FR-001 to FR-017, SC-001 to SC-008 | Present, with the same meaning. |

## Action

Proceed. No remediation pass was needed (0 of 2 used). Both "changed" items are deliberate, are explained in research.md, and are listed in the completion summary for the user to review.
