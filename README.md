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
| `ledger.py` | Evidence ledger. Every numeric claim must be recorded with value, unit, source file, locator (page/clause/table), method. Unsourced entries are refused; before `done`, the summary is scanned and any number+unit (or bare number) with no ledger entry fails the gate and triggers a fix round. |
| `units.py` | Unit/dimension checker. Parses compound units (`kN/m^2`, `N/mm2`, `kg/m3`), reduces to SI dimensions, converts, checks equation consistency and order-of-magnitude sanity. Exposed as the `check_units` tool. |
| `clauses.py` | Code-clause lookup. Indexes the task container's own documents by clause/section headings; `lookup_clause` returns document + clause id + snippet so citations come from the task files, not model memory. |
| `failures.py` | Failure taxonomy (`unit_error`, `wrong_clause`, `unsupported_claim`, `misread_callout`, `missing_deliverable`, …). Every verifier gap, gate violation, tool error, and timeout is categorised and counted — the raw material for a dev-set failure breakdown and ablation. |
| `budget.py` | Budget-aware escalation. Plan/work/verify shares adapt to total task time; fix rounds (max 2) are only started while the remaining budget funds them; prompts tighten (conserve → wrap-up) as time runs down. |
| `checkpoint.py` | Checkpoint/resume. State (plan, summary, ledger, failures, fix round) is written after every stage to `<workdir>/.ple-harness/` with a `partial_summary.md`, so a timeout still leaves a graded partial and a same-session reconnect resumes at verification. |
| `bridge.py` | Serve protocol v1: WebSocket on `0.0.0.0:$PORT`, `exec`/`read_file`/`write_file`/`http` requests, `log`/`usage` frames, `done`/`error` finish, cancel grace for partial summaries. |
| `harness.py` | Role prompts, tool dispatch (container tools + local tools + task MCP servers for the worker), model loop with retries, context trimming, Claude cache marks, verification-before-done. |

Verification before done: deterministic gate first (ledger + unit
magnitude), then the model verifier; gaps go back to the worker for
at most two fix rounds, subject to the remaining budget.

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
