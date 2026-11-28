# Implementation status — 2026-11-28

## Prototype evidence — PR #1

The approved prototype changes are on branch `codex/p0-langgraph-runtime-ci` and remain in an open draft pull request. The current reviewed code revision is `2f4e894661b98a30f30a1a3e45fd9392369b841d`; this revision is clean in GitHub's committed branch state.

- GitHub Actions run [46132073613](https://github.com/engot143-oss/LangGraph/actions/runs/46132073613), executed against revision `2f4e894661b98a30f30a1a3e45fd9392369b841d`: **PASS**.
- Named CI checks: pinned dependency installation, `python -m compileall -q src tests`, and `python -m unittest discover -s tests -v`.
- Test result: **38 passed, 0 skipped**.
- The tests run on GitHub's Linux runner with the pinned LangGraph and SQLite checkpoint dependencies. Test workers and repositories are synthetic; no external model/provider is called.

## Capability evidence

| Capability | Status | Evidence and limits |
|---|---|---|
| Role-specific patch boundaries | **Implemented / Tested** | Full patch paths are validated before application. Builder and test-author mixed allowed/forbidden patches in both orders are rejected; tests compare changed paths and workspace content hashes. |
| Patch failure atomicity | **Implemented / Tested** | A failure injected after Git applies a patch restores the workspace snapshot. Rename/copy and symlink-mode patches are rejected; deletions are path-checked. Existing symlink traversal is blocked. |
| Expected-red gate | **Implemented / Tested** | A completed Python unittest report must contain exactly one assertion failure with the approved marker inside that failure record. Passing runs, unrelated errors, timeouts, truncated output, and malformed results do not authorize the builder. Output artifacts retain stdout/stderr digests, exit status, timeout/truncation metadata, and the combined log digest. This parser is scoped to standard unittest output. |
| Source and scope binding | **Implemented / Tested** | Approval binds a clean source identity derived from HEAD and its Git tree. A changed or dirty source is rejected before authorization. Red evidence, builder context, checks, checkpointed task state, and external-review requests carry the source identity and scope digest; review must echo both. |
| Patch replay | **Implemented / Tested** | Reapplying the same already-applied patch is recognized through reverse-apply validation. A completed review/repair state also survives a SQLite checkpoint close/reopen without repeating worker calls. |
| Bytecode handling | **Implemented / Tested** | Change and patch accounting consistently excludes `.pyc`, `.pyo`, and `__pycache__`; attempts to patch those paths are rejected. Python's cache prefix is redirected to sandbox `/tmp`, outside the worktree. Tests verify bytecode cannot conceal a source edit. |
| Crash recovery at every mutation boundary | **Unverified / Incomplete** | Patch rollback and idempotent replay are covered, and checkpoint reopen is tested at review/repair state. Process interruption at each boundary (during patch application, between mutation and checkpoint persistence, during test execution, and at repair exhaustion) is not yet exhaustively fault-injected or reconciled with the registry. |
| Bubblewrap isolation on a real host | **Unverified** | CI exercises controlled synthetic subprocess fixtures and command construction; it does not establish that Bubblewrap isolation works on the target host. |
| Windows isolation | **Unverified** | No Windows sandbox is included or exercised. |
| Production integrations | **Unverified / Not implemented** | AVA authorization adapter, authenticated BumbleB transport, deployment workflow, and memory-service connection remain outside this prototype. |

## Review gates

The evidence supports review of the **defined synthetic prototype scope**. It does not establish production readiness. The open PR remains draft and unmerged.

Remaining prototype work before a stronger acceptance verdict:

1. Add fault-injection coverage for the interruption points listed above and verify repair-budget reconciliation after restart.
2. Exercise the configured Bubblewrap sandbox on an appropriate Linux host.
3. Keep Windows isolation and production integrations marked unverified until exercised in their intended environments.

## Earlier validation context

The baseline environment recorded before this PR had 10 core tests passing and the LangGraph integration smoke test skipped because LangGraph was not installed. The local Bubblewrap probe was blocked by the host's network-namespace restrictions. Those baseline results are separate from the current GitHub Actions evidence.
