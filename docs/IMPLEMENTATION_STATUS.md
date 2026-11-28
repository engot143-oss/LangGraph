# Implementation status — 2026-11-28

## Prototype evidence — PR #1

The approved prototype changes are on branch `codex/p0-langgraph-runtime-ci` and remain in an open draft pull request. The current code revision is `398099b11d9c3a4c9f2f21540393775873701e98`; it is committed to the branch with no uncommitted workspace state.

- GitHub Actions run [46132605295](https://github.com/engot143-oss/LangGraph/actions/runs/46132605295), executed against this exact code revision: **PASS**.
- Named CI checks: pinned dependency installation, `python -m compileall -q src tests`, and `python -m unittest discover -s tests -v`.
- Test result: **41 passed, 0 skipped**.
- CI runs on GitHub's Linux runner with pinned LangGraph and SQLite checkpoint dependencies. Tests use synthetic repositories and deterministic workers; no external model/provider is called.

## Capability evidence

| Capability | Status | Evidence and limits |
|---|---|---|
| Role-specific patch boundaries | **Implemented / Tested** | Full patch paths are validated before application. Builder and test-author mixed allowed/forbidden patches in both orders are rejected; tests compare changed paths and workspace content hashes. |
| Patch failure atomicity | **Implemented / Tested** | A failure injected after Git applies a patch restores the workspace snapshot. Rename/copy, symlink-mode, and generated-bytecode patches are rejected; deletions are path-checked. Existing symlink traversal is blocked. |
| Expected-red gate | **Implemented / Tested** | Completed Python unittest output must show exactly one assertion failure with the approved marker inside that failure record. Passing runs, unrelated errors, timeouts, truncated output, and malformed results do not authorize the builder. Evidence separates outcome, execution status, gate status, and reason, and keeps bounded outputs in content-addressed artifacts. The parser is scoped to standard unittest output. |
| Source and scope binding | **Implemented / Tested** | Approval binds a clean source identity derived from HEAD and its Git tree. Changed or dirty sources are rejected before authorization. Red evidence, worker context, checks, checkpointed task state, and external review carry the source identity and scope digest; review must echo both. |
| Patch replay and worker replay | **Implemented / Tested** | An already-applied patch is recognized through reverse-apply validation. Tests simulate interruption after both test-author and builder patches are applied, reopen the SQLite-backed graph, and verify that the patch remains intact and workflow resumes with new bounded worker/operation IDs. |
| Repair budget across checkpoint reopen | **Implemented / Tested** | A review-required repair survives SQLite close/reopen; the stored repair count remains 1 and prior worker calls are not repeated. The repair-limit test blocks after the configured number of failed attempts. Restart specifically at the exhausted limit remains unverified. |
| Bytecode handling | **Implemented / Tested** | Change and patch accounting excludes `.pyc`, `.pyo`, and `__pycache__`; agent patches to those paths are rejected. Python cache output is redirected to sandbox `/tmp`. Tests verify that bytecode does not hide source changes. |
| Process kill during Git patch application | **Unverified** | Exceptions after an applied patch roll back, and completed patches replay safely after checkpoint loss. A hard process termination mid-`git apply` is not fault-injected. |
| Bubblewrap isolation on a real host | **Unverified** | CI checks command construction and uses controlled synthetic subprocess fixtures; it does not establish Bubblewrap isolation on the target host. |
| Windows isolation | **Unverified** | No Windows sandbox is included or exercised. |
| Production integrations | **Unverified / Not implemented** | AVA authorization adapter, authenticated BumbleB transport, deployment workflow, and memory-service connection remain outside this prototype. |

## Review gates

The evidence supports review of the **defined synthetic prototype scope**, subject to the remaining recovery limit above. It does not establish production readiness. The pull request remains draft and unmerged.

Remaining high-value checks:

1. Fault-inject process termination during Git patch application and restart at the repair limit.
2. Exercise Bubblewrap in an appropriate Linux environment.
3. Keep Windows isolation and production integrations unverified until tested in their intended environments.

## Earlier validation context

The baseline environment recorded before this PR had 10 core tests passing and the LangGraph integration smoke test skipped because LangGraph was not installed. The local Bubblewrap probe was blocked by the host's network-namespace restrictions. Those results are separate from the current GitHub Actions evidence.
