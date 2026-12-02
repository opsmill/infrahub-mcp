# Session-branch test map (T002)

This table lists every test collected from `tests/unit/test_session_branch_validation.py` and `tests/unit/test_reset_session_branch.py` at commit `1a7f7d9`, before any session-branch test was rewritten.
Each parametrized case has its own row.
T009 fills the replacement column with the new test that covers each old test, and then deletes both old files.

Total: 57 collected tests.

| Old test (file::Class::test name) | Replacement |
| --- | --- |
| `tests/unit/test_session_branch_validation.py::TestGetOrCreateSessionBranch::test_returns_cached_branch_when_it_still_exists` | |
| `tests/unit/test_session_branch_validation.py::TestGetOrCreateSessionBranch::test_reuses_writable_statuses[OPEN]` | |
| `tests/unit/test_session_branch_validation.py::TestGetOrCreateSessionBranch::test_reuses_writable_statuses[NEED_REBASE]` | |
| `tests/unit/test_session_branch_validation.py::TestGetOrCreateSessionBranch::test_recreates_when_cached_branch_was_deleted` | |
| `tests/unit/test_session_branch_validation.py::TestGetOrCreateSessionBranch::test_recovers_when_cached_branch_unwritable[MERGED]` | |
| `tests/unit/test_session_branch_validation.py::TestGetOrCreateSessionBranch::test_recovers_when_cached_branch_unwritable[DELETING]` | |
| `tests/unit/test_session_branch_validation.py::TestGetOrCreateSessionBranch::test_creates_when_no_cached_branch` | |
| `tests/unit/test_session_branch_validation.py::TestGetOrCreateSessionBranch::test_recovery_isolated_per_session` | |
| `tests/unit/test_session_branch_validation.py::TestGetOrCreateSessionBranch::test_concurrent_first_writes_converge_on_one_branch` | |
| `tests/unit/test_session_branch_validation.py::TestSessionKey::test_uses_validated_session_id_when_present` | |
| `tests/unit/test_session_branch_validation.py::TestSessionKey::test_reads_session_id_from_real_sdk_session[2025-06-18-abc-session:abc]` | |
| `tests/unit/test_session_branch_validation.py::TestSessionKey::test_reads_session_id_from_real_sdk_session[2026-07-28-None-process]` | |
| `tests/unit/test_session_branch_validation.py::TestSessionKey::test_ignores_unvalidated_session_id_header` | |
| `tests/unit/test_session_branch_validation.py::TestSessionKey::test_falls_back_to_process_key_without_session_or_credentials` | |
| `tests/unit/test_session_branch_validation.py::TestSessionKey::test_uses_hashed_caller_identity_without_session_id` | |
| `tests/unit/test_session_branch_validation.py::TestSessionKey::test_session_id_cannot_cross_callers` | |
| `tests/unit/test_session_branch_validation.py::TestSessionKey::test_branch_survives_new_session_object_per_call` | |
| `tests/unit/test_session_branch_validation.py::TestCallerIdentity::test_oidc_identity_differs_per_subject` | |
| `tests/unit/test_session_branch_validation.py::TestCallerIdentity::test_oidc_identity_stable_across_tokens_of_one_subject` | |
| `tests/unit/test_session_branch_validation.py::TestCallerIdentity::test_oidc_identity_uses_token_subject_without_sub_claim` | |
| `tests/unit/test_session_branch_validation.py::TestCallerIdentity::test_oidc_without_subject_uses_stable_user_claim` | |
| `tests/unit/test_session_branch_validation.py::TestCallerIdentity::test_oidc_tokens_without_user_claim_never_collide` | |
| `tests/unit/test_session_branch_validation.py::TestSessionStateLifecycle::test_least_recently_used_entry_dropped_past_limit` | |
| `tests/unit/test_session_branch_validation.py::TestSessionStateLifecycle::test_reading_a_branch_keeps_its_key_from_eviction` | |
| `tests/unit/test_session_branch_validation.py::TestSessionStateLifecycle::test_lock_trim_skips_locks_in_use` | |
| `tests/unit/test_session_branch_validation.py::TestSessionStateLifecycle::test_lock_with_waiters_is_not_dropped_after_release` | |
| `tests/unit/test_session_branch_validation.py::TestBranchNameConforms::test_default_pattern[mcp/session-20260604-ab12cd34-True]` | |
| `tests/unit/test_session_branch_validation.py::TestBranchNameConforms::test_default_pattern[mcp/session-2026-ab12cd34-False]` | |
| `tests/unit/test_session_branch_validation.py::TestBranchNameConforms::test_default_pattern[mcp/session-20260604-ZZZZ-False]` | |
| `tests/unit/test_session_branch_validation.py::TestBranchNameConforms::test_default_pattern[totally-random-name-False]` | |
| `tests/unit/test_session_branch_validation.py::TestBranchNameConforms::test_default_pattern[mcp/session-20260604-ab12cd34/extra-False]` | |
| `tests/unit/test_session_branch_validation.py::TestBranchNameConforms::test_fixed_pattern_requires_exact_match` | |
| `tests/unit/test_session_branch_validation.py::TestBranchNameConforms::test_user_placeholder_respects_separators` | |
| `tests/unit/test_session_branch_validation.py::TestBranchNameConforms::test_rejects_disallowed_characters` | |
| `tests/unit/test_reset_session_branch.py::TestResetSessionBranch::test_reset_no_arg_clears_entry` | |
| `tests/unit/test_reset_session_branch.py::TestResetSessionBranch::test_reset_no_arg_safe_when_empty` | |
| `tests/unit/test_reset_session_branch.py::TestResetSessionBranch::test_switch_to_existing_writable` | |
| `tests/unit/test_reset_session_branch.py::TestResetSessionBranch::test_create_on_conformant_missing` | |
| `tests/unit/test_reset_session_branch.py::TestResetSessionBranch::test_error_on_nonconformant_missing` | |
| `tests/unit/test_reset_session_branch.py::TestResetSessionBranch::test_reject_default_branch` | |
| `tests/unit/test_reset_session_branch.py::TestResetSessionBranch::test_reject_merged_target` | |
| `tests/unit/test_reset_session_branch.py::TestResetSessionBranch::test_reject_branch_resolving_to_default` | |
| `tests/unit/test_reset_session_branch.py::TestResetSessionBranch::test_switch_isolated_per_session` | |
| `tests/unit/test_reset_session_branch.py::TestReadOnlyWriteRecovery::test_merged_branch_confirmed_then_cleared_and_raises` | |
| `tests/unit/test_reset_session_branch.py::TestReadOnlyWriteRecovery::test_read_only_attribute_error_does_not_clear` | |
| `tests/unit/test_reset_session_branch.py::TestReadOnlyWriteRecovery::test_non_read_only_error_is_noop` | |
| `tests/unit/test_reset_session_branch.py::TestPrivilegedMutationGuard::test_blocks_privileged_mutations[mutation { BranchMerge(data: {name: "x"}) { ok } }]` | |
| `tests/unit/test_reset_session_branch.py::TestPrivilegedMutationGuard::test_blocks_privileged_mutations[mutation { BranchRebase(data: {name: "x"}) { ok } }]` | |
| `tests/unit/test_reset_session_branch.py::TestPrivilegedMutationGuard::test_blocks_privileged_mutations[mutation { BranchDelete(data: {name: "x"}) { ok } }]` | |
| `tests/unit/test_reset_session_branch.py::TestPrivilegedMutationGuard::test_blocks_privileged_mutations[mutation { BranchCreate(data: {name: "x"}) { ok } }]` | |
| `tests/unit/test_reset_session_branch.py::TestPrivilegedMutationGuard::test_blocks_privileged_mutations[mutation { SchemaDropdownAdd(data: {}) { ok } }]` | |
| `tests/unit/test_reset_session_branch.py::TestPrivilegedMutationGuard::test_blocks_privileged_mutations[mutation { SchemaEnumRemove(data: {}) { ok } }]` | |
| `tests/unit/test_reset_session_branch.py::TestPrivilegedMutationGuard::test_blocks_privileged_mutation_in_inline_fragment` | |
| `tests/unit/test_reset_session_branch.py::TestPrivilegedMutationGuard::test_blocks_privileged_mutation_in_fragment_spread` | |
| `tests/unit/test_reset_session_branch.py::TestPrivilegedMutationGuard::test_rejects_non_mutation_operation` | |
| `tests/unit/test_reset_session_branch.py::TestPrivilegedMutationGuard::test_allows_normal_node_mutation` | |
| `tests/unit/test_reset_session_branch.py::TestPrivilegedMutationGuard::test_rejects_invalid_syntax` | |
