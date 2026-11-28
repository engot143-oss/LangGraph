# Implementation status — 2026-11-28

## Current branch verification — proposal implementation PR #1

The approved prototype work is implemented on branch `codex/p0-langgraph-runtime-ci` and remains under draft PR review. It includes pull-request/main CI, LangGraph runtime tests, idempotent attempt replay, workspace recovery on preflight retry, and an enforced test-first workflow.

- Latest GitHub Actions run [46126714800](https://github.com/engot143-oss/LangGraph/actions/runs/46126714800): **PASS**.
- `python -m compileall -q src tests`: PASS.
- `python -m unittest discover -s tests -v`: 26 tests PASS, 0 skipped, using pinned LangGraph and SQLite checkpoint dependencies.
- Normal task flow is investigator → test author → builder. The test-author patch is restricted to approved test paths; its fixed command must fail, include the exact approved red marker, and finish without timeout or truncated output before the builder is called. The builder is blocked from modifying test-author paths. The same test-first command must pass after the implementation patch.
- The approved test-first fields (paths, command, marker, or explicit exception) are included in the task approval digest and persisted task specification. Repair attempts reuse the recorded red-test evidence.
- Tests also verify that a mismatched red marker blocks the builder and that a builder patch overlapping test-author scope is rejected.
- Run [46126561436](https://github.com/engot143-oss/LangGraph/actions/runs/46126561436) exposed command deserialization and cumulative patch-path defects in the first implementation. Both were corrected; run 46126714800 passed afterward.
- Integration fixtures use synthetic repositories, a deterministic fake backend, and a fake sandbox. They do not call a real model/provider, execute repository-supplied commands, or prove Bubblewrap or Windows isolation.

This evidence applies to the PR branch and GitHub-hosted Linux runner. It does not imply the change is merged or runnable on Eric's PC.

## Baseline local validation — 2026-11-27

Before the PR branch changes, the recorded development environment had 10 core tests passing and the LangGraph integration smoke test skipped because LangGraph was not installed. The local Bubblewrap probe was blocked because the host denied network-namespace setup.

## Remaining deployment blockers

1. Implement and verify the AVA authorization adapter. The packaged default denies all tasks.
2. Implement the selected model backend and provider/tool contract. The default makes no model call.
3. Implement a BumbleB transport/operator resume path and authenticate its evidence. The current tests verify structure and digest binding, not reviewer authenticity.
4. Select and validate a Windows sandbox for the stated target PC. The included executor supports Linux Bubblewrap only. Never bypass the sandbox gate.
5. Add registry/checkpoint reconciliation for crash points beyond the tested persisted review interrupt, plus workspace ownership persistence, retention/cleanup, backup/restore, and monitoring.
6. Run security review and bounded concurrency/failure-recovery tests on the actual deployment host.

## Decision

The controlled scaffold remains **not production-ready** and must not be treated as an active build coordinator until deployment blockers pass on the target host. Test-first enforcement is implemented and CI-verified for synthetic Linux fixtures; production sandbox and host behavior remain unverified. BumbleB remains independent and outside the graph worker pool; Glow remains advisor-only; Agent7 remains external; memory remains a separate one-way GlowIndex → RAG path.
