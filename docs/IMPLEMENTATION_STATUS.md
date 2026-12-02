# Implementation status — 2026-11-28

## Prototype evidence — PR #1

The approved prototype scaffold merged in PR #1 at commit `a6c1a248814f8c95f52ee272f122c411de3fd533`. The merged CI run [46134868756](https://github.com/engot143-oss/LangGraph/actions/runs/46134868756) passed **45 tests, 0 skipped** on the merge commit.

- The merged PR head was `7836f7186bb5201992f908a886444886c7ed0ce2`.
- CI ran pinned dependency installation, `python -m compileall -q src tests`, and `python -m unittest discover -s tests -v`.
- The CI tests use synthetic repositories and deterministic workers; no external or local model is called.

## Current local work

The Windows checkout at `E:\enriq\ContextBridge\LangGraph-reconciliation-work` is on branch `codex/checkpoint-registry-reconciliation`, based on the merged commit above.

- Checkpoint/registry mismatch recovery is implemented and covered by a regression test. On disagreement, it blocks before repeating worker or sandbox side effects and records an event.
- An opt-in loopback-only Ollama adapter is implemented. The default remains no-call. It requests structured JSON, passes no tools, bounds time and response size, validates the response, and rejects investigator patches.
- A synthetic model-backed LangGraph run passed in Docker: local `llama3.1:8b` handled only the investigator role, the deterministic fixture handled the builder role, and execution stopped at the external review interrupt. A fake sandbox ran no repository code. The temporary loopback proxy was container-only and forwarded only `/api/chat`; project source remained read-only. A native Windows graph run remains unsupported because the sandbox module imports Linux-only `resource`.
- Docker compile check: **PASS**. Full suite: **53 passed, 0 skipped**. Docker mounted the source read-only; tests used synthetic workers.
- These changes remain local and uncommitted; they have not been pushed, merged, or deployed.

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
| Checkpoint/registry reconciliation | **Implemented / Tested locally** | A resumed review checkpoint is compared with durable task, attempt, source-scope, patch digest, and acceptance records before the review interrupt. A synthetic mismatch blocks before worker/sandbox replay and writes a durable event. If durable state is already terminal, that state is preserved and surfaced separately in graph state and the event payload; a regression test covers this case. |
| Local Ollama adapter | **Implemented / Tested locally** | Opt-in loopback-only `/api/chat`, structured JSON schema, no tools, bounded request/response, and strict role output checks. Six adapter contract tests passed; a synthetic investigator call through `execute_worker` to local `llama3.1:8b` returned the marker in evidence with no patch. A synthetic model-backed LangGraph investigator run reached the review interrupt in Docker with a fake sandbox; model-driven code changes and production isolation remain unverified. |
| Bubblewrap isolation on a real host | **Unverified** | CI checks command construction and uses controlled synthetic subprocess fixtures; it does not establish Bubblewrap isolation on the target host. |
| Windows isolation | **Unverified** | No Windows sandbox is included or exercised. |
| Production integrations | **Unverified / Not implemented** | AVA authorization adapter, authenticated BumbleB transport, deployment workflow, and memory-service connection remain outside this prototype. |

## Review gates

The evidence supports review of the **defined synthetic prototype scope**, including one local-model investigator path through LangGraph. Power-loss behavior, host-specific isolation, model-driven code changes, and production model governance remain unverified. It does not establish production readiness. PR #1 is merged; the reconciliation and local-model adapter changes described above remain local and uncommitted.

Remaining high-value checks:

1. Test recovery from machine power loss if that stronger durability claim is required.
2. Exercise Bubblewrap in an appropriate Linux environment.
3. Run the model-backed investigator path with the real Bubblewrap sandbox against a synthetic task in a supported Linux environment. The Docker graph smoke used a fake sandbox and ran no repository-provided code or validation commands. The Windows attempt was blocked because `sandbox.py` imports Linux-only `resource`; no compatibility shim or isolation bypass was used. Keep Windows isolation and production integrations unverified until tested in their intended environments.

## Earlier validation context

The baseline environment recorded before this PR had 10 core tests passing and the LangGraph integration smoke test skipped because LangGraph was not installed. The local Bubblewrap probe was blocked by the host's network-namespace restrictions. Those results are separate from the current GitHub Actions evidence.
