# Glow Independence LangGraph scaffold

Version: `0.1.0`  
Status: **implemented prototype scaffold; not production-ready**

This package implements the first bounded build/repair vertical slice described in the Dynamic Agent Framework source: approved bug-fix task → investigator → builder → isolated validation → external BumbleB review. LangGraph owns workflow continuation; SQLite is the task/attempt/worker/operation record. A deterministic controller owns policy and worker limits.

## Boundaries

- BumbleB is an external reviewer reached through a LangGraph interrupt. It is never spawned as a worker. Agent7 and Glow are also outside the worker pool.
- The separate memory-sync protocol exposes GlowIndex read and RAG write only. This prototype does not connect to either service.
- The default policy gate denies execution, and the default model backend makes no call. A task also needs an exact approval scope digest. Paid calls are disabled by default.
- Repository code runs only through the Linux Bubblewrap sandbox after its isolation probe succeeds. There is no host-execution fallback.
- Repository code is cloned from a clean Git working tree into a framework-owned workspace. Patches are path-scoped and content-addressed.
- Checkpointer serialization disables pickle fallback. LangGraph checkpoints do not replace the SQLite registry.

## What is missing before deployment

1. A verified AVA authorization adapter and durable approval/revocation contract.
2. A selected model provider/backend and structured-output contract. The supplied Azure snippet hosts an Agent Framework toolbox, but does not establish LangGraph integration or a model/tool call contract; no Azure calls are made here.
3. A BumbleB transport and operator flow for resuming review interrupts. The graph validates that review evidence names BumbleB and matches task, attempt, and patch digest.
4. The target PC is Windows. The included runner is Linux Bubblewrap only; a Windows isolation backend and its threat-model validation are required before using it on that PC.
5. Dependency mounts, observability, retention/cleanup policy, backup/restore, migration, load/concurrency testing, and security review.

These are deployment blockers, not reasons to bypass the guards. In the development workspace the Bubblewrap probe fails because the host denies creation of the network namespace. LangGraph is also absent, so the graph has not been executed there.

## Local development

Requires Python 3.12, Git, LangGraph `1.2.24`, and `langgraph-checkpoint-sqlite` `3.1.3`.

```sh
python -m pip install -e .
PYTHONPATH=src python -m unittest discover -s tests -v
glow-independence health
```

The health command exits nonzero unless Python, SQLite, LangGraph, SQLite checkpoint support, and the sandbox probe all pass. The core tests use only temporary synthetic repositories; they do not run repository-provided code.

## Module map

| Module | Responsibility |
|---|---|
| `workflow.py` | Fixed LangGraph build/repair graph and BumbleB interrupt |
| `controller.py`, `policy.py` | Deterministic worker allowlist, scope digest, fail-closed policy boundary |
| `registry.py` | SQLite task, attempt, worker, acceptance, event, and side-effect ledger |
| `workspace.py`, `sandbox.py` | Clean Git clone, patch scope, Bubblewrap-only execution |
| `workers.py` | Skill catalog, dynamic worker allocation, provider interface, no-call default |
| `memory.py` | One-way GlowIndex → RAG interfaces (separate from build graph) |
| `artifacts.py` | SHA-256-addressed artifacts with read-time integrity checks |
```