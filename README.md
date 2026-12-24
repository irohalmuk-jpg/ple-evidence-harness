# ple-evidence-harness

Agent harness for *Physical-Engineering's Last Exam* (Google Agent
Harness competition, Kaggle). A plan → work → verify loop on
`google-cloud/claude-opus-5-5`, extended with deterministic gates so
the failure modes that dominate long-horizon engineering tasks —
unsourced numbers, unit slips, clauses recalled from memory instead
of read, premature stopping — are caught by code, not by prompting
harder.

## Architecture

Three roles in separate conversations (planner read-only, worker with
full tools, verifier fresh with task + plan + summary + ledger),
plus local deterministic modules wired into the loop:

| Module | What it does in the loop |
|---|---|
| `ledger.py` | Evidence ledger. Every numeric claim must be recorded with value, unit, source file, locator (page/clause/table/JSON pointer), method. Unsourced entries are refused, duplicates are merged (one short "already recorded" reply instead of a fresh entry), and before `done` the summary is scanned: any number+unit (or bare number) with no ledger entry fails the gate and triggers a fix round. Prompts get a capped compact rendering, not the full table. |
| `units.py` | Unit/dimension checker. Parses compound units (`kN/m^2`, `N/mm2`, `kg/m3`), reduces to SI dimensions, converts, checks equation consistency and order-of-magnitude sanity. Exposed as the `check_units` tool. |
| `clauses.py` | Code-clause lookup. Indexes the task container's own documents by clause/section headings; JSON briefs are parsed (embedded brief text becomes a document keyed by JSON pointer, scalar leaves become citable `pointer = value` lines). `lookup_clause` returns document + clause id + snippet so citations come from the task files, not model memory. Files are listed by relative path and re-joined for reading, so path-translating sessions cannot silently index 0 documents. |
| `failures.py` | Failure taxonomy (`unit_error`, `wrong_clause`, `unsupported_claim`, `misread_callout`, `missing_deliverable`, …). Every verifier gap, gate violation, tool error, and timeout is categorised and counted — the raw material for a dev-set failure breakdown and ablation. |
| `budget.py` | Budget-aware escalation, time and tokens. Plan/work/verify time shares adapt to total task time; a hard per-task token budget (default 800k gross, `HARNESS_TOKEN_BUDGET`, or evaluator limits) has cumulative stage ceilings (plan 15% / work 75% / verify 85% / fix 100%) so unspent planner budget rolls to the worker but the planner can never eat the worker's share. Fix rounds (max 2) start only while time and tokens fund them. |
| `checkpoint.py` | Checkpoint/resume + early deliverable. State is written after every stage (and periodically during work) to `<workdir>/.ple-harness/`; a structured partial deliverable is seeded at the start of the work stage in the required path/format (valid JSON/CSV/IFC skeleton/markdown; sidecar for binary formats; existing stubs are never overwritten) and refreshed until the worker replaces it, so a timeout or budget stop still leaves a graded file. Same-session reconnect resumes at verification. |
| `bridge.py` | Serve protocol v1: WebSocket on `0.0.0.0:$PORT`, `exec`/`read_file`/`write_file`/`http` requests, `log`/`usage` frames, `done`/`error` finish, cancel grace for partial summaries. |
| `harness.py` | Role prompts, tool dispatch (container tools + local tools + task MCP servers for the worker), model loop with retries and HARD per-stage ceilings (planner 8 model / 24 tool calls, worker 60/240, verifier 12/36, fix 30/120; `record_evidence` counts; env `HARNESS_<STAGE>_MAX_CALLS` etc.), history compaction + aggressive tool-result clipping, Claude cache marks, verification-before-done. Hitting any ceiling forces a no-tools wrap-up call (if the token budget affords it) and transition to the next stage, with a synthesised partial plan if the planner produced none. |

Verification before done: deterministic gate first (ledger + unit
magnitude), then the model verifier; gaps go back to the worker for
at most two fix rounds, subject to the remaining time/token budget.

Phase-4 hardening (from the first subset run, where the planner
looped on duplicate evidence until a 200k cap died before the worker
started): the hard stage ceilings, ledger dedupe, JSON-brief clause
indexing, early seeded deliverable, prompt compaction (a phase-3-sized
history compacts from >25k to <12k estimated prompt tokens in tests),
and the token budget above. Regression tests: `tests/test_phase4.py`.

Ablation toggles (default on): `HARNESS_LEDGER_GATE=0`,
`HARNESS_CLAUSE_LOOKUP=0`, `HARNESS_UNIT_CHECK=0`.

## Setup

Submission entry (`submission.yaml`): model
`google-cloud/claude-opus-5-5`; the evaluator installs
`requirements.txt` into `/opt/harness/venv` and runs
`serve.py`, which binds `0.0.0.0:$PORT`. Model credentials arrive
via environment (`MODEL_NAME`, `OPENAI_BASE_URL`, `OPENAI_API_KEY`);
no keys live in this repo.

Local development:

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt

# unit tests (deterministic components, no model/Docker needed)
.venv/bin/python -m unittest discover -s tests -v

# protocol smoke test: binds serve.py, sends a task frame, expects done
.venv/bin/python tests/smoke_serve.py
```

`HARNESS_SMOKE=1` makes `solve()` return without a model call; it
exists only for the local protocol smoke test and is never set by
the evaluator.

## License

MIT (see `LICENSE`).
