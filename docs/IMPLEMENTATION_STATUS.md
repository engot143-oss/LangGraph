# Implementation status — 2026-11-27

## Delivered

Prototype v0.1.0 implements the core controlled build/repair package: typed task and review contracts, exact-scope approval digest, default deny policy, deterministic internal worker allowlist, SQLite task/attempt/worker/operation ledger, content-addressed artifacts, clean Git clone and scoped patch flow, Bubblewrap-only sandbox, LangGraph build/repair state graph, external BumbleB interrupt, one-way GlowIndex-to-RAG protocol, CLI health report, and local contract tests.

The LangGraph state graph is implemented in source but could not be imported or run in this environment because LangGraph is not installed. No package installation was attempted because the configured network does not permit package-index access.

## Validation evidence

- `python -m compileall -q src tests`: PASS.
- `PYTHONPATH=src python -m unittest discover -s tests -v`: 10 core tests PASS; 1 LangGraph integration test SKIPPED because LangGraph is not installed.
- Synthetic Git repo clone, scoped patch application, and explicit owner-token cleanup test: PASS.
- `PYTHONPATH=src python -m glow_independence.cli health`: correctly exits 2 and reports BLOCKED for LangGraph, SQLite checkpoint package, and sandbox; Python and SQLite are healthy.
- Bubblewrap probe detail: `bwrap: loopback: Failed to create NETLINK_ROUTE socket: Operation not permitted`.
- No repository code, provider/model call, Azure resource, PC service, or GitHub write was executed.

## Remaining deployment blockers

1. Install/resolve and pin the approved LangGraph runtime on the target environment; run graph compile, checkpoint, resume-interrupt, repair-loop, and restart/replay integration tests.
2. Implement and verify the AVA authorization adapter. The packaged default denies all tasks.
3. Implement the selected model backend and provider/tool contract. The default makes no model call. The supplied Azure Agent Framework toolbox sample is not itself a LangGraph adapter.
4. Implement a BumbleB transport/review-resume operator path and authenticate its evidence.
5. Select and validate a Windows sandbox for Eric's target PC. The included executor supports Linux Bubblewrap only. Never bypass the sandbox gate.
6. Add operations for workspace ownership persistence, safe retention/cleanup, backup/restore, and monitoring before deployment.
7. Run security review and bounded concurrency/failure-recovery tests on the actual deployment host.

## Decision

The bounded implementation scaffold is complete for review and further integration. It is **not production-ready** and must not be treated as an active build coordinator until the blockers above pass on the target host. BumbleB remains independent and outside the graph worker pool; Glow remains advisor-only; Agent7 remains external; memory remains a separate one-way GlowIndex → RAG path.
