# Implementation status — 2026-11-28

## Current branch verification — proposal implementation PR #1

The first approved proposal tranche is implemented on branch `codex/p0-langgraph-runtime-ci` and is under draft PR review. This branch adds pull-request/main CI, executes the pinned LangGraph runtime tests, and makes repeated `Running → Running` attempt transitions idempotent for safe checkpoint replay.

- GitHub Actions: [run 46124698696](https://github.com/engot143-oss/LangGraph/actions/runs/46124698696): PASS.
- `python -m compileall -q src tests`: PASS.
- `python -m unittest discover -s tests -v`: 19 tests PASS, 0 skipped, with the pinned LangGraph and SQLite checkpoint dependencies installed.
- Runtime coverage includes required checkpointer, default-deny preflight before workspace/worker side effects, checkpoint persistence across closing and reopening the registry/checkpointer, accepted review completion, mismatched and malformed review rejection, reviewer rejection, reviewer-requested repair, deterministic-check repair, and repair-limit blocking.
- Integration fixtures use synthetic repositories, a deterministic fake backend, and a fake sandbox. They do not call a real model/provider, do not execute repository-supplied commands, and do not prove Bubblewrap or Windows isolation.
- The initial CI run failed on the new replay regression (`Running → Running`); the registry fix was followed by a green full suite. The expanded review-routing tests also passed in run 46124698696.

This evidence applies to the PR branch and the GitHub-hosted Linux runner. It does not imply the change is merged or runnable on Eric's PC.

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

The controlled scaffold remains **not production-ready** and must not be treated as an active build coordinator until deployment blockers pass on the target host. BumbleB remains independent and outside the graph worker pool; Glow remains advisor-only; Agent7 remains external; memory remains a separate one-way GlowIndex → RAG path.
