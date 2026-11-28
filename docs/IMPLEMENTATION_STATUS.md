# Implementation status — 2026-11-28

## Prototype evidence — PR #1

The approved prototype work is on branch `codex/p0-langgraph-runtime-ci` and remains in an open draft pull request. The reviewed code revision is `9a6a863a6d5e8c0391933f4b739c5a4639e1e467`; it is committed to the branch with no uncommitted workspace state.

- GitHub Actions run [46133294259](https://github.com/engot143-oss/LangGraph/actions/runs/46133294259): **PASS** on PR merge commit `ea971f27dfca0de849b803fb988647f3568ced61`, containing PR head `0f79f626d41a17247f97f4acd6df9aedb6607a85` and base `ba167a6a2fd61cd28ced15c8624e0e43ae5841cb`.
- Named CI checks: pinned dependency installation, `python -m compileall -q src tests`, and `python -m unittest discover -s tests -v`.
- Test result: **43 passed, 0 skipped**.
- CI runs on GitHub's Linux runner with pinned LangGraph and SQLite checkpoint dependencies. Tests use synthetic repositories and deterministic workers; no external model/provider is called.

## Capability evidence

| Capability | Status | Evidence and limits |
|---|---|---|
| Role-specific patch boundaries | **Implemented / Tested** | Full patch paths are validated before application. Builder and test-author mixed allowed/forbidden patches in both orders are rejected; tests compare changed paths and workspace content hashes. |
| Patch failure atomicity | **Implemented / Tested** | A failure injected after Git applies a patch restores the workspace snapshot. Rename/copy, symlink-mode, and generated-bytecode patches are rejected; deletions are path-checked. Existing symlink traversal is rejected before patch application and is covered by a regression test. |
| Expected-red gate | **Implemented / Tested** | Completed Python unittest output must show exactly one assertion failure, with the approved marker on its `AssertionError` line. Passing runs, unrelated errors, timeouts, truncated output, markers printed outside the assertion, and malformed results do not authorize the builder. Outcome, execution status, gate status, and reason are separate; bounded output is retained in content-addressed artifacts. The parser is scoped to standard unittest output. |
| Source and scope binding | **Implemented / Tested** | Approval binds a clean source identity derived from HEAD and its Git tree. Changed or dirty sources are rejected before authorization, and workspace creation rechecks the approved identity before and after cloning. Red evidence, worker context, checks, checkpointed task state, and external review carry the source identity and scope digest; review must echo both. |
| Patch and worker replay | **Implemented / Tested** | Already-applied patches are recognized through reverse-apply validation. Tests interrupt after both test-author and builder patches are applied, reopen the SQLite-backed graph, and verify that the patch stays intact and the workflow resumes using new bounded worker/operation IDs. |
| Repair budget across checkpoint reopen | **Implemented / Tested** | A review-required repair survives SQLite close/reopen; the stored repair count remains 1 and prior worker calls are not repeated. The repair-limit test blocks after the configured number of failed attempts. Restart at the exhausted repair limit is exercised by reopening and invoking the graph; it remains blocked with the configured repair count and no worker calls or checks are repeated. |
| Bytecode handling | **Implemented / Tested** | Change and patch accounting excludes `.pyc`, `.pyo`, and `__pycache__`; agent patches to those paths are rejected. Python cache output is redirected to sandbox `/tmp`. Tests verify bytecode does not hide source changes. |
| Recovery after interruption during patch application | **Implemented / Tested** | A durable pre-patch journal restores the workspace snapshot on recovery. A regression test kills a subprocess after the first file of a multi-file patch is applied, then verifies rollback before workspace reuse. Power-loss behavior remains unverified. |
| Bubblewrap isolation on a real host | **Unverified** | CI checks command construction and uses controlled synthetic subprocess fixtures; it does not establish Bubblewrap isolation on the target host. |
| Windows isolation | **Unverified** | No Windows sandbox is included or exercised. |
| Production integrations | **Unverified / Not implemented** | AVA authorization adapter, authenticated BumbleB transport, deployment workflow, and memory-service connection remain outside this prototype. |

## Review gates

The evidence supports review of the **defined synthetic prototype scope**, subject to the remaining recovery limits above. It does not establish production readiness. The pull request remains draft and unmerged.

Remaining high-value checks:

1. Exercise actual OS-level process termination during Git patch application; the deterministic interruption test covers recovery logic but is not a real SIGKILL/power-loss test.
2. Exercise Bubblewrap in an appropriate Linux environment.
3. Keep Windows isolation and production integrations unverified until tested in their intended environments.

## Earlier validation context

The baseline environment recorded before this PR had 10 core tests passing and the LangGraph integration smoke test skipped because LangGraph was not installed. The local Bubblewrap probe was blocked by the host's network-namespace restrictions. Those results are separate from the current GitHub Actions evidence.
