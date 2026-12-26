"""Plan -> work -> verify harness with deterministic evidence gates.

Roles (separate conversations, same model):
  planner  read-only tools + clause lookup + evidence recording;
           produces deliverable plan with sources for given numbers.
  worker   full tools (bash/read/write, task MCP servers, and the
           local deterministic tools below); writes deliverables and
           the summary that becomes the final message.
  verifier fresh conversation with task + plan + summary + the
           evidence ledger; replies PASS or tagged gaps.

Deterministic differentiators, all wired into the loop (not prompts
only): evidence ledger gate before done (``ledger.py``), unit /
dimension checker tool (``units.py``), local code-clause index over
the task documents (``clauses.py``), failure taxonomy recording of
every gap (``failures.py``), budget-aware stage allocation with
escalation (``budget.py``), checkpoint/resume with a partial
deliverable in the container (``checkpoint.py``), and verification
before done with at most two fix rounds.

Ablation toggles (default on): HARNESS_LEDGER_GATE=0,
HARNESS_CLAUSE_LOOKUP=0, HARNESS_UNIT_CHECK=0.
Smoke mode for local protocol tests: HARNESS_SMOKE=1 (no model call).
"""

from __future__ import annotations

import asyncio
import json
import os
import re

import bridge
import budget as budget_mod
import checkpoint
import clauses
import failures
import ledger as ledger_mod
import units

MODEL = os.environ.get("MODEL_NAME", "claude-opus-5-5")
EFFORT = os.environ.get("REASONING_EFFORT") or (
    "max" if any(m in MODEL.lower() for m in ("claude", "glm", "gpt-6"))
    else "high")
MAX_OUTPUT_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "16000"))
# Tool results are clipped hard and old ones compacted away (see
# _compact): phase 3 prompts reached 25-28k tokens/call by resending
# full tool output and ledger every call.
RESULT_CHARS = int(os.environ.get("HARNESS_RESULT_CHARS", "3500"))
PROMPT_CHAR_BUDGET = int(os.environ.get("HARNESS_PROMPT_CHAR_BUDGET",
                                        "36000"))
RETRY_WAITS = (5, 15, 30, 60, 120)
MAX_NUDGES = 3
# Hard per-stage ceilings: (model calls, tool calls, output tokens/call).
# The planner ceiling is the phase-3 fix -- 11 planner calls burned the
# whole 200k cap and the worker never started. record_evidence counts
# as a tool call like any other. Env: HARNESS_<STAGE>_MAX_CALLS,
# HARNESS_<STAGE>_MAX_TOOL_CALLS, HARNESS_<STAGE>_MAX_OUTPUT.
STAGE_LIMITS = {"plan": (8, 24, 4000), "work": (60, 240, 16000),
                "verify": (12, 36, 3000), "fix": (30, 120, 16000)}


def stage_limits(stage: str) -> tuple[int, int, int]:
    calls, tools, output = STAGE_LIMITS.get(stage, STAGE_LIMITS["work"])
    prefix = f"HARNESS_{stage.upper()}_"
    return (budget_mod._env_int(prefix + "MAX_CALLS", calls),
            budget_mod._env_int(prefix + "MAX_TOOL_CALLS", tools),
            budget_mod._env_int(prefix + "MAX_OUTPUT", output))
CONTEXT_FULL = re.compile(
    r"context.?(length|window)|prompt is too long|maximum prompt length"
    r"|exceed[^.]{0,40}(token|context)", re.I)
WRAP_UP = {"role": "user",
           "content": "Time is up for this step. Stop and reply with your answer."}

_client = None


def get_client():
    global _client
    if _client is None:
        import openai  # lazy: smoke/unit tests need no SDK or key
        _client = openai.AsyncOpenAI(max_retries=5, timeout=1800)
    return _client


def _toggle(name: str) -> bool:
    return os.environ.get(name, "1") != "0"


class State:
    """Per-task deterministic state shared across roles."""

    def __init__(self, session) -> None:
        self.session = session
        self.ledger = ledger_mod.Ledger()
        self.failures = failures.FailureLog()
        self.index = clauses.ClauseIndex()
        self.index_ready = False
        self.budget = budget_mod.Budget(session.time_left())
        self.tokens = budget_mod.TokenBudget.from_limits(
            getattr(session, "limits", None))
        self.plan = ""
        self.summary = ""
        self.fix_round = 0
        self.deliverables: list[str] = []
        self.baseline: dict = {}  # contract file hashes before work
        self.written: set[str] = set()  # contract paths worker wrote
        self.brief_index = ""
        self.seeded: set[str] = set()  # placeholders we may refresh
        self.mcp_tools: list[dict] = []
        self.mcp_routes: dict[str, tuple[str, str]] = {}

    async def seed_deliverables(self) -> None:
        """Early partial deliverable(s), refreshed at checkpoints."""
        if not self.deliverables:
            return
        seeded = await checkpoint.seed_deliverables(
            self.session, self.session.workdir, self.deliverables,
            self.plan, self.ledger.entries, refresh=set(self.seeded))
        new = [p for p in seeded if p not in self.seeded]
        self.seeded.update(seeded)
        if new:
            await self.session.log(
                f"seeded partial deliverable(s): {', '.join(new)}")

    async def checkpoint(self, stage: str) -> None:
        state = checkpoint.make_state(
            session_id=self.session.session_id, stage=stage,
            plan=self.plan, summary=self.summary,
            fix_round=self.fix_round, ledger=self.ledger.to_dict(),
            failures=self.failures.to_dict())
        local = os.environ.get("HARNESS_CHECKPOINT_PATH")
        if local:
            try:
                checkpoint.save_local(local, state)
            except OSError:
                pass
        try:
            await checkpoint.save_remote(self.session,
                                         self.session.workdir, state)
        except (bridge.TaskError, bridge.Cancelled):
            pass  # checkpointing must never kill the run
        await self.seed_deliverables()

    def deliverable_written(self) -> bool:
        # Primary contract file specifically: writing an inner
        # csv named in the plan must not cancel the write reserve
        # while output/submission.zip is still the fallback
        # (measured 25 Dec 2026 rerun, scores stayed 0).
        return (not self.deliverables
                or self.deliverables[0] in self.written)

    def contract_note(self) -> str:
        if not self.deliverables:
            return ("DELIVERABLE CONTRACT: none identified from the "
                    "instruction; find the Expected output / "
                    "submission file first and write it.")
        stubs = [p for p in self.deliverables if self.baseline.get(p)]
        note = ("DELIVERABLE CONTRACT (the grader reads exactly "
                "these files; done is refused while any is missing, "
                "placeholder, or byte-identical to its starting "
                "stub): " + ", ".join(self.deliverables))
        if stubs:
            note += ("; already present as task stubs you MUST "
                     "overwrite: " + ", ".join(stubs))
        return note

    async def clause_lookup(self, query: str) -> str:
        if not _toggle("HARNESS_CLAUSE_LOOKUP"):
            return "clause lookup disabled (ablation toggle)"
        if not self.index_ready:
            self.index_ready = True
            summary = await self.index.build_from_session(
                self.session, self.session.workdir)
            await self.session.log(summary)
        return self.index.render(query)


# ---------------------------------------------------------------- tools
def _tool(name: str, description: str, properties: dict,
          required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "required": required}}}


_STR = {"type": "string"}
_NUM = {"type": "number"}
BASH = _tool("bash", "Run a bash command in the task container (120 s limit).",
             {"command": _STR}, ["command"])
READ = _tool("read_file",
             "Read a text file from the task container. Long files "
             "are clipped; pass offset (chars) + max_chars to read "
             "the rest in chunks instead of re-reading from zero.",
             {"path": _STR, "offset": {"type": "integer"},
              "max_chars": {"type": "integer"}}, ["path"])
WRITE = _tool("write_file", "Create or overwrite a file; parent folders are created.",
              {"path": _STR, "content": _STR}, ["path", "content"])
RECORD_EVIDENCE = _tool(
    "record_evidence",
    "Record a numeric claim ONCE in the evidence ledger BEFORE it "
    "appears in any deliverable or summary. Duplicates are merged and "
    "waste a call; unsourced claims are refused and the final summary "
    "is gated against this ledger.",
    {"claim": _STR, "value": _NUM, "unit": _STR, "source": _STR,
     "locator": _STR, "method": {"type": "string",
                                 "enum": list(ledger_mod.METHODS)}},
    ["claim", "value", "source"])
CHECK_UNITS = _tool(
    "check_units",
    "Deterministic unit/dimension check: give lhs_unit and rhs_unit of an "
    "equation, or value+unit (+optional convert_to) for conversion and "
    "magnitude sanity. Use for every derived quantity.",
    {"lhs_unit": _STR, "rhs_unit": _STR, "value": _NUM, "unit": _STR,
     "convert_to": _STR}, [])
LOOKUP_CLAUSE = _tool(
    "lookup_clause",
    "Search the task's own documents (codes, briefs, data sheets) for a "
    "clause/section. Cite the returned document + clause, never memory.",
    {"query": _STR}, ["query"])
RECORD_FAILURE = _tool(
    "record_failure",
    "Record a failure you hit (tool error, dead end) under the taxonomy.",
    {"detail": _STR,
     "category": {"type": "string", "enum": list(failures.CATEGORIES)}},
    ["detail"])

PLANNER_TOOLS = [BASH, READ, LOOKUP_CLAUSE, RECORD_EVIDENCE]
WORKER_TOOLS = [BASH, READ, WRITE, LOOKUP_CLAUSE, RECORD_EVIDENCE,
                CHECK_UNITS, RECORD_FAILURE]
VERIFIER_TOOLS = [BASH, READ, LOOKUP_CLAUSE, CHECK_UNITS]


def _clip(text: str) -> str:
    if len(text) <= RESULT_CHARS:
        return text
    half = RESULT_CHARS // 2
    return (f"{text[:half]}\n[... {len(text) - RESULT_CHARS} characters "
            f"cut ...]\n{text[-half:]}")


async def dispatch(state: State, name: str, args: dict) -> str:
    session = state.session
    if getattr(state, "write_only", False) and name in (
            "read_file", "lookup_clause"):
        return ("error: DELIVERABLE RESERVE is active; exploration "
                "tools are disabled until the primary deliverable "
                "file is written. Write it now with write_file/bash.")
    if getattr(state, "write_only", False) and name == "bash":
        cmd = str(args.get("command") or "")
        if not any(mark in cmd for mark in
                   (">", "tee ", "zip", "cp ", "mv ", "mkdir",
                    "python", "open(", ".write")):
            return ("error: DELIVERABLE RESERVE is active; bash "
                    "exploration is disabled. Use bash only to "
                    "create/package the deliverable now.")
    try:
        if name == "bash":
            command = str(args["command"])
            if any(mark in command for mark in
                   (">", "tee ", "open(", ".write", "cp ", "mv ")):
                for path in state.deliverables:
                    if path in command or path.rsplit("/", 1)[-1] in command:
                        state.written.add(path)
            result = await session.exec(command)
            return _clip(f"exit code {result.get('exit_code')}\n"
                         f"{result.get('output', '')}")
        if name == "read_file":
            text = (await session.read_file(str(args["path"]))).decode(
                "utf-8", "replace")
            offset = max(0, int(args.get("offset") or 0))
            limit = int(args.get("max_chars") or RESULT_CHARS)
            chunk = text[offset:offset + max(500, limit)]
            if offset or offset + len(chunk) < len(text):
                chunk += (f"\n[read_file: chars {offset}-"
                          f"{offset + len(chunk)} of {len(text)}; "
                          f"next offset={offset + len(chunk)}]")
            return _clip(chunk)
        if name == "write_file":
            size = await session.write_file(str(args["path"]),
                                            str(args["content"]))
            # Real worker output replaces our placeholder: stop
            # refreshing it at checkpoints.
            written = str(args["path"])
            for path in state.deliverables:
                if written.endswith(path) or path.endswith(written):
                    state.written.add(path)
            state.seeded = {p for p in state.seeded
                            if not (written.endswith(p)
                                    or p.endswith(written))}
            return f"wrote {size} bytes to {args['path']}"
        if name == "record_evidence":
            entry_id, created = state.ledger.add_entry(
                claim=args.get("claim", ""), value=args.get("value"),
                unit=args.get("unit", ""), source=args.get("source", ""),
                locator=args.get("locator", ""),
                method=args.get("method", "computed"))
            if not created:
                return (f"duplicate of {entry_id}: already recorded. "
                        "Do not record it again; move on.")
            return f"recorded {entry_id} in the evidence ledger"
        if name == "check_units":
            if not _toggle("HARNESS_UNIT_CHECK"):
                return "unit checker disabled (ablation toggle)"
            if args.get("lhs_unit") and args.get("rhs_unit"):
                return json.dumps(units.check(args["lhs_unit"],
                                              args["rhs_unit"]))
            value, unit = float(args["value"]), str(args["unit"])
            result = units.magnitude_check(value, unit)
            if args.get("convert_to"):
                result["converted"] = units.convert(
                    value, unit, str(args["convert_to"]))
                result["convert_to"] = args["convert_to"]
            return json.dumps(result)
        if name == "lookup_clause":
            return await state.clause_lookup(str(args["query"]))
        if name == "record_failure":
            category = state.failures.record(
                str(args["detail"]), stage="worker",
                category=args.get("category"))
            return f"failure recorded as {category}"
        if name in state.mcp_routes:
            url, tool_name = state.mcp_routes[name]
            return _clip(await mcp_call(state, url, tool_name, args))
        return f"error: there is no tool named {name}"
    except bridge.Cancelled:
        raise
    except Exception as exc:  # tool errors go back to the model, not fatal
        state.failures.record(f"{name}: {type(exc).__name__}: {exc}",
                              stage="tool", category="tool_error")
        return f"error: {type(exc).__name__}: {exc}"


# ------------------------------------------------------------------ MCP
async def _mcp_rpc(session, url: str, method: str, params: dict,
                   headers: dict, notify: bool = False):
    message = {"jsonrpc": "2.0", "method": method, "params": params}
    if not notify:
        message["id"] = 1
    reply = await session.http(url, "POST", headers,
                               json.dumps(message).encode())
    for key, value in reply["headers"].items():
        if key.lower() == "mcp-session-id":
            headers["Mcp-Session-Id"] = value
    if notify:
        return None
    body = reply["body"].decode("utf-8", "replace").strip()
    chunks = [body] if body.startswith(("{", "[")) else [
        "\n".join(line[5:].lstrip() for line in block.splitlines()
                  if line.startswith("data:"))
        for block in re.split(r"\r?\n\r?\n", body)]
    for chunk in filter(None, chunks):
        try:
            data = json.loads(chunk)
        except ValueError:
            continue
        for item in (data if isinstance(data, list) else [data]):
            if isinstance(item, dict) and "result" in item:
                return item["result"]
            if isinstance(item, dict) and "error" in item:
                raise bridge.TaskError(f"MCP {method}: {item['error']}")
    raise bridge.TaskError(f"MCP {method}: no result in reply")


async def discover_mcp(state: State) -> None:
    """Expose task MCP tools to the worker; failures are non-fatal."""
    session = state.session
    for server in session.mcp_servers[:4]:
        url, name = str(server.get("url") or ""), str(server.get("name") or "mcp")
        if not url:
            continue
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        try:
            init = await _mcp_rpc(session, url, "initialize", {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "ple-evidence-harness",
                               "version": "1.0"}}, headers)
            headers["MCP-Protocol-Version"] = str(
                (init or {}).get("protocolVersion") or "2025-06-18")
            await _mcp_rpc(session, url, "notifications/initialized", {},
                           headers, notify=True)
            listed = await _mcp_rpc(session, url, "tools/list", {}, headers)
        except Exception as exc:
            await session.log(f"mcp {name}: discovery failed ({exc})")
            continue
        state.__dict__.setdefault("_mcp_headers", {})[url] = headers
        for tool in (listed or {}).get("tools", [])[:60]:
            tool_name = tool.get("name")
            if not tool_name:
                continue
            exposed = f"mcp__{name}__{tool_name}"[:64]
            schema = tool.get("inputSchema")
            if not isinstance(schema, dict) or schema.get("type") != "object":
                schema = {"type": "object", "properties": {}}
            state.mcp_tools.append({"type": "function", "function": {
                "name": exposed,
                "description": str(tool.get("description") or "")[:1000],
                "parameters": schema}})
            state.mcp_routes[exposed] = (url, tool_name)
    if state.mcp_tools:
        await session.log(f"mcp: {len(state.mcp_tools)} tools exposed to worker")


async def mcp_call(state: State, url: str, tool_name: str, args: dict) -> str:
    # Reuse the headers discovery negotiated (Mcp-Session-Id, protocol
    # version); fall back to bare headers for stateless servers.
    stored = state.__dict__.get("_mcp_headers", {}).get(url)
    headers = dict(stored) if stored else {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"}
    result = await _mcp_rpc(state.session, url, "tools/call",
                            {"name": tool_name, "arguments": args}, headers)
    return json.dumps(result)[:RESULT_CHARS]


# ------------------------------------------------------------- agent loop
PLANNER = """You plan an engineering task another engineer will carry out in a Linux container with no internet. Inspect the task files with your tools (bash starts in {workdir}); do not create or change files. You have a HARD call budget (stated in the task message): batch independent tool calls in one reply, keep tool output small (grep/head, never cat whole files), record_evidence ONCE per given numeric datum (source = file, locator = page/clause/table/JSON pointer), and stop exploring in time to write the plan -- a partial plan on time beats perfect exploration with no plan. Use lookup_clause for governing clauses. Then reply with the plan: each deliverable with exact path and format, required contents, data and method, clauses that govern it, and how to verify each key number."""

WORKER = """You are an expert engineer working in a Linux container with no internet; bash starts in {workdir}. Follow the plan, correcting it where the files show it is wrong. Keep tool output small (grep/head/tail, never cat whole large files) and batch independent calls. Rules that are enforced deterministically: (1) record_evidence ONCE for EVERY numeric claim before it appears in a deliverable or your summary, with source + locator -- unsourced numbers fail the final gate, duplicates waste calls; (2) cite code clauses found via lookup_clause (document + clause id), never from memory; (3) run check_units on every derived quantity; (4) compute with code, not by hand; (5) FIRST REAL DELIVERABLE BY YOUR 8TH MODEL CALL: write the complete deliverable file(s) with every required section/file inside the zip, using best current numbers, BEFORE deep exploration -- then iterate in place. A run that explores first and writes last scores 0 (measured repeatedly); an imperfect early submission earns partial credit. BINARY FORMATS ARE REAL OR ZERO: a .docx/.xlsx/.pptx/.pdf deliverable (including inside submission.zip) must be a genuine file of that format generated by code (python zipfile/openpyxl/python-docx/reportlab or similar) -- markdown text written into a binary extension is corrupt, scores 0, and fails the deterministic gate; verify each binary deliverable opens (zip test / %PDF header) before finishing. Re-open each deliverable to check it. Finish by replying without a tool call: a short summary of each deliverable, its path, and the key results (only numbers already in the evidence ledger)."""

VERIFIER = """You check an engineer's work in a Linux container (bash starts in {workdir}). You get the task, the plan, the summary, and the evidence ledger. Open every deliverable and check path, format, completeness, and key numbers (recompute; use check_units and lookup_clause). Do not create or change files. If everything holds, reply with the single word PASS. Otherwise reply with a numbered list of gaps, each prefixed with a taxonomy tag like [unit_error], [wrong_clause], [unsupported_claim], [missing_deliverable], [arithmetic], [misread_callout], [premature_stop], specific enough to fix."""


def _marked(messages: list[dict]) -> list[dict]:
    if "claude" not in MODEL.lower():
        return messages
    out = list(messages)
    for i in {0, len(out) - 1}:
        content = out[i].get("content")
        if isinstance(content, str) and content:
            out[i] = {**out[i], "content": [{
                "type": "text", "text": content,
                "cache_control": {"type": "ephemeral"}}]}
    return out


def _message_chars(message: dict) -> int:
    total = len(str(message.get("content") or ""))
    for call in message.get("tool_calls") or []:
        total += len(str((call.get("function") or {}).get("arguments")
                         or ""))
    return total


def estimate_prompt_tokens(messages: list[dict],
                           tools: list[dict] | None = None) -> int:
    """Rough prompt size (chars/4) for budget decisions before a call."""
    chars = sum(_message_chars(m) for m in messages)
    if tools:
        chars += len(json.dumps(tools))
    return chars // 4 + 64


def _compact(messages: list[dict],
             char_budget: int = PROMPT_CHAR_BUDGET) -> bool:
    """Shrink history so prompt/call stays far below phase-3 levels.

    Old tool results are capped aggressively (the last four stay
    fuller), old write_file arguments -- whole deliverables resent
    every call -- are stubbed, and if the history is still over the
    char budget the oldest tool results collapse to a stub line.
    System + task messages are never touched. Returns True if
    anything was cut.
    """
    changed = False
    tool_idx = [n for n, m in enumerate(messages)
                if m.get("role") == "tool"]
    keep_full = set(tool_idx[-4:])
    for n, message in enumerate(messages):
        if n < 2:
            continue
        if message.get("role") == "tool" and n not in keep_full:
            content = str(message.get("content") or "")
            if len(content) > 2500:
                message["content"] = (
                    content[:2500]
                    + f"\n[... trimmed {len(content) - 2500} chars; "
                      "re-read the file if needed]")
                changed = True
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            args = str(fn.get("arguments") or "")
            if len(args) > 1200 and n < len(messages) - 2:
                fn["arguments"] = '{"_trimmed": true}'
                changed = True
    total = sum(_message_chars(m) for m in messages)
    for n in tool_idx:
        if total <= char_budget:
            break
        content = str(messages[n].get("content") or "")
        if len(content) <= 400:
            continue
        stub = (content[:300]
                + f"\n[... tool result compacted, {len(content)} chars "
                  "originally; re-run/re-read if needed]")
        total -= len(content) - len(stub)
        messages[n]["content"] = stub
        changed = True
    return changed


def _shorten(messages: list[dict]) -> bool:
    """Context-full recovery: compact harder than the routine pass."""
    return _compact(messages, char_budget=PROMPT_CHAR_BUDGET // 2)


async def agent(state: State, messages: list[dict], tools: list[dict],
                wrap_remaining: float, final: bool = False,
                stage: str = "work", on_batch=None) -> str:
    """Tool-calling loop with hard call/tool/token ceilings per stage.

    The loop ends -- with one final no-tools wrap-up call if the token
    budget affords it, otherwise with whatever partial text exists --
    when ANY ceiling is hit: model calls, tool calls (record_evidence
    included), the stage's cumulative token cap, or the time wrap
    threshold. That forced transition is what phase 3 lacked: the
    planner looped on duplicate evidence until the global cap killed
    the run before the worker ever started.
    """
    session = state.session
    client = get_client()
    max_calls, max_tools, stage_output = stage_limits(stage)
    nudges, head, waits = 0, "", iter(RETRY_WAITS)
    calls = tools_used = 0
    forced = warned = reserve_warned = False
    while True:
        _compact(messages)
        left = session.time_left()
        time_wrap = left is not None and left < wrap_remaining
        limit = ""
        if calls >= max_calls:
            limit = f"{stage} model-call limit {max_calls} reached"
        elif tools_used >= max_tools:
            limit = f"{stage} tool-call limit {max_tools} reached"
        elif state.tokens.stage_exhausted(stage):
            limit = (f"{stage} token ceiling "
                     f"{state.tokens.stage_cap(stage):,} reached "
                     f"(spent {state.tokens.spent:,})")
        if limit and not forced:
            forced = True
            await session.log(f"forced transition: {limit}")
            state.failures.record(limit, stage=stage,
                                  category="premature_stop")
            messages.append({"role": "user", "content":
                             f"Budget limit: {limit}. Stop exploring "
                             "and reply NOW with your best answer from "
                             "what you already have. No more tool calls."})
        wrap_up = time_wrap or forced
        if time_wrap and not forced and messages[-1:] != [WRAP_UP]:
            note = state.budget.escalation_note(left)
            messages.append({"role": "user", "content":
                             (note + " " if note else "") + WRAP_UP["content"]})
        est_prompt = estimate_prompt_tokens(messages, tools)
        wanted = min(stage_output, MAX_OUTPUT_TOKENS,
                     2500 if wrap_up else stage_output)
        afford = state.tokens.affordable_output(
            stage, est_prompt, wanted, final=wrap_up)
        if afford < 256:
            if not wrap_up:
                # Stage ceiling cannot fund this call; fall through to
                # the forced wrap-up, which may use the global remainder.
                forced = True
                await session.log(
                    f"forced transition: {stage} token ceiling cannot "
                    f"fund next call (est prompt {est_prompt:,})")
                messages.append({"role": "user", "content":
                                 "Token budget for this stage is spent. "
                                 "Reply NOW with your best answer from "
                                 "what you already have. No tool calls."})
                continue
            await session.log(
                f"{stage}: token budget cannot fund wrap-up call "
                f"(est prompt {est_prompt:,}, remaining "
                f"{state.tokens.remaining():,}); returning partial")
            return head
        timeout = None
        if left is not None:
            timeout = min(240.0, left) if wrap_up else max(
                1.0, left - wrap_remaining)
        calls += 1  # attempts count: retries must not bypass the cap
        try:
            reply = await asyncio.wait_for(
                client.chat.completions.create(
                    model=MODEL, messages=_marked(messages), tools=tools,
                    tool_choice="none" if wrap_up else "auto",
                    reasoning_effort=EFFORT,
                    max_completion_tokens=afford),
                timeout)
        except asyncio.TimeoutError:
            if wrap_up:
                state.failures.record("stage wrap-up timed out",
                                      stage="agent", category="timeout")
                return head
            continue
        except Exception as exc:  # openai.APIError and transport errors
            status = getattr(exc, "status_code", None)
            if status == 400 and CONTEXT_FULL.search(str(exc)) and _shorten(messages):
                await session.log("context full: cut old tool results")
                continue
            wait = next(waits, None)
            if wait is None or not (status is None or status in (408, 409, 429)
                                    or (isinstance(status, int) and status >= 500)):
                raise
            await session.log(f"model call failed ({str(exc)[:160]}); retry in {wait}s")
            await asyncio.sleep(wait)
            continue
        waits = iter(RETRY_WAITS)
        message = reply.choices[0].message
        cut = reply.choices[0].finish_reason == "length"
        text = head + (message.content or "")
        usage = getattr(reply, "usage", None)
        if usage:
            details = getattr(usage, "prompt_tokens_details", None)
            state.tokens.record(stage, usage.prompt_tokens,
                                usage.completion_tokens)
            await session.usage(MODEL, usage.prompt_tokens,
                                usage.completion_tokens,
                                getattr(details, "cached_tokens", 0) or 0)
        else:
            # No usage from the provider: charge the estimate so the
            # budget still binds instead of silently not existing.
            state.tokens.record(stage, est_prompt,
                                max(1, len(text) // 4))
        if final and text:
            session.final_message = text
        turn = message.model_dump(exclude_none=True)
        if wrap_up or not message.tool_calls:
            turn.pop("tool_calls", None)
            if message.content:
                messages.append(turn)
            if wrap_up or (message.content and not cut) or nudges == MAX_NUDGES:
                return text
            nudges, head = nudges + 1, text
            messages.append({"role": "user", "content":
                             "Your reply was cut off; continue where it stopped."
                             if cut else "Continue, and finish with your answer."})
            continue
        nudges, head = 0, ""
        messages.append(turn)
        for call in turn["tool_calls"]:
            fn = call["function"]
            await session.log(f"{fn['name']} {str(fn.get('arguments'))[:200]}")
            if tools_used >= max_tools:
                content = (f"error: {stage} tool-call limit {max_tools} "
                           "reached; reply with your answer now")
            else:
                tools_used += 1  # record_evidence counts too
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                    if not isinstance(args, dict):
                        raise TypeError("arguments are not a JSON object")
                    fn["arguments"] = json.dumps(args)
                except (TypeError, ValueError) as exc:
                    fn["arguments"] = "{}"
                    content = f"error: arguments are not a JSON object ({exc}); resend"
                else:
                    content = await dispatch(state, fn["name"], args)
            messages.append({"role": "tool", "tool_call_id": call["id"],
                             "content": content})
        if on_batch is not None:
            await on_batch()
        if (stage in ("work", "fix") and not reserve_warned
                and not forced and reserve_due(
                    calls, max_calls, tools_used, max_tools,
                    not state.deliverable_written(),
                    token_fraction=(state.tokens.spent / state.tokens.total
                                    if state.tokens.enabled else 0.0))):
            reserve_warned = True
            state.write_only = True
            await session.log("deliverable reserve: exploration "
                              "budget spent, write now")
            messages.append({"role": "user", "content":
                             "DELIVERABLE RESERVE: exploration budget of this "
                             "stage is used and no deliverable file "
                             "has been written yet. Stop exploring. "
                             "The remaining steps are reserved for "
                             "writing and verifying the deliverable "
                             "contract files NOW, even if imperfect; "
                             "improve after a first real version "
                             "exists. " + state.contract_note()})
        if not warned and not forced and (
                calls >= max(1, int(max_calls * 0.75))
                or tools_used >= max(1, int(max_tools * 0.75))):
            warned = True
            messages.append({"role": "user", "content":
                             f"Budget warning: {stage} has used {calls}/"
                             f"{max_calls} model calls and {tools_used}/"
                             f"{max_tools} tool calls. Finish soon; do "
                             "not re-record evidence or re-read files."})


def reserve_due(calls: int, max_calls: int, tools_used: int,
                max_tools: int, needs_write: bool,
                token_fraction: float = 0.0) -> bool:
    """Writing reserve triggers on TOKENS, not just calls.

    Measured 25 Dec 2026: prompts ~25k tokens/call exhaust the
    800k budget in ~34 work calls, so a 75%-of-60-calls reserve
    never fired and usable zips were 360-byte fallbacks scoring 0.
    Reserve at 45% of token budget or 50% of calls/tools.
    """
    if not needs_write:
        return False
    return (token_fraction >= 0.45
            or calls >= max(1, int(max_calls * 0.5))
            or tools_used >= max(1, int(max_tools * 0.5)))


def _conversation(system: str, session, prompt: str) -> list[dict]:
    return [{"role": "system",
             "content": system.format(workdir=session.workdir)},
            {"role": "user", "content": prompt}]


async def solve(session) -> str:
    if os.environ.get("HARNESS_SMOKE") == "1":
        await session.log("smoke mode: no model call")
        return "smoke ok: harness bound, task received, done frame sent"
    if not (os.environ.get("OPENAI_API_KEY")
            or os.environ.get("MODEL_API_KEY")):
        raise RuntimeError(
            "no model credentials in environment "
            "(OPENAI_API_KEY / MODEL_API_KEY unset)")
    state = State(session)
    budget = state.budget
    await session.log(budget.allocation_table())
    await session.log(state.tokens.table())
    task = session.instruction
    batches = {"n": 0}

    async def on_batch() -> None:
        # Refresh checkpoint + seeded partial deliverable regularly
        # during work, not only at stage ends: a timeout mid-work
        # must still leave a current partial file behind.
        batches["n"] += 1
        if batches["n"] % 6 == 0:
            await state.checkpoint("working")

    # Preflight, before any model call: identify the deliverable
    # contract from the instruction, snapshot stub hashes, and index
    # the full brief deterministically. Artifacts run 51715786525
    # scored 0 because none of this existed: the stub passed the
    # gate and the worker ended on "the brief was truncated".
    state.deliverables = checkpoint.deliverable_contract(task)
    state.baseline = await checkpoint.snapshot_baseline(
        session, session.workdir, state.deliverables)
    await session.log(state.contract_note())
    if _toggle("HARNESS_CLAUSE_LOOKUP") and not state.index_ready:
        state.index_ready = True
        await session.log(await state.index.build_from_session(
            session, session.workdir))
    state.brief_index = state.index.brief_summary()
    await session.log(state.brief_index[:1000])
    preflight = (state.contract_note() + "\n\n" + state.brief_index
                 + "\nThe brief is fully indexed above; use "
                 "lookup_clause for exact text and read_file with "
                 "offset/max_chars for long files. Never end a "
                 "stage saying the brief was truncated.")

    # Resume: same-session checkpoint with plan+summary skips replanning.
    resumed = await checkpoint.load_remote(session, session.workdir)
    if checkpoint.is_resumable(resumed, session.session_id):
        state.plan = resumed["plan"]
        state.summary = resumed["summary"]
        state.fix_round = int(resumed.get("fix_round") or 0)
        state.ledger = ledger_mod.Ledger.from_dict(resumed.get("ledger"))
        state.failures = failures.FailureLog.from_dict(resumed.get("failures"))
        session.final_message = state.summary
        await session.log("resumed from checkpoint at verification stage")
        if not state.deliverables:
            state.deliverables = checkpoint.extract_deliverable_paths(
                state.plan, task)
            state.baseline = await checkpoint.snapshot_baseline(
                session, session.workdir, state.deliverables)
        await state.seed_deliverables()
        work = _conversation(
            WORKER, session,
            f"{task}\n\n## Plan\n{state.plan[:12000]}\n\n"
            f"## Previous summary\n{state.summary[:6000]}\n\n"
            "You are resuming; fix gaps the reviewer raises and keep "
            "the evidence ledger complete.")
    else:
        plan_calls, plan_tools, _ = stage_limits("plan")
        state.plan = await agent(
            state,
            _conversation(PLANNER, session,
                          f"{task}\n\n{preflight}\n\n"
                          f"[Planner budget: at most "
                          f"{plan_calls} model calls and {plan_tools} "
                          "tool calls, then you must reply with the "
                          "plan. Batch calls; record each datum once.]"),
            PLANNER_TOOLS, budget.wrap_threshold("plan"), stage="plan")
        if len(state.plan.strip()) < 200:
            # Forced transition with no usable plan text: synthesise a
            # partial plan from the ledger so the worker still starts
            # (phase 3 died here with no deliverable at all).
            state.plan = (
                "Partial plan (planner budget exhausted; verify "
                "against the task files before relying on it).\n\n"
                "Deliverables: as named in the task instruction; "
                "write a first version of each immediately, then "
                "improve.\n\nEvidence recorded while planning:\n"
                + state.ledger.render_compact(4000))
            await session.log("planner returned no usable plan; "
                              "synthesised partial plan from ledger")
        await session.log(f"plan: {state.plan[:1000]}")
        if not state.deliverables:
            state.deliverables = checkpoint.extract_deliverable_paths(
                state.plan, task)
            state.baseline = await checkpoint.snapshot_baseline(
                session, session.workdir, state.deliverables)
            await session.log(state.contract_note())
        await state.seed_deliverables()
        await state.checkpoint("planned")
        await discover_mcp(state)
        work = _conversation(
            WORKER, session,
            f"{task}\n\n{preflight}\n\n## Plan\n{state.plan[:12000]}")
        state.summary = await agent(
            state, work, WORKER_TOOLS + state.mcp_tools,
            budget.wrap_threshold("work"), final=True, stage="work",
            on_batch=on_batch)
        await state.checkpoint("worked")

    # Verify before done: deterministic gate first, then model verifier,
    # at most two fix rounds and only while the budget funds them.
    while state.fix_round < budget_mod.MAX_FIX_ROUNDS:
        remaining = session.time_left()
        if state.fix_round >= budget.fix_rounds_allowed(remaining):
            await session.log("budget: no further fix round funded")
            break
        if not budget.can_start("verify", remaining):
            break
        # Deterministic deliverable gate first, always: a seeded
        # checkpoint placeholder (or missing file) is not done, no
        # matter what the summary or model verifier says. This is
        # the kit smoke failure of 25 Dec 2026 (hello.txt left as
        # placeholder after 38 requests).
        gaps: list[str] = await checkpoint.deliverable_gaps(
            session, session.workdir, state.deliverables,
            baseline=state.baseline, require_contract=True)
        if _toggle("HARNESS_LEDGER_GATE"):
            gaps += state.ledger.verify_text(state.summary, task)
            gaps += [f"[unit_error] {w}"
                     for w in state.ledger.magnitude_warnings()]
        if gaps:
            verdict = "\n".join(f"{i}. {g}" for i, g in enumerate(gaps, 1))
            await session.log(f"deterministic gate refused done:\n{verdict[:1500]}")
        elif state.tokens.stage_exhausted("verify"):
            await session.log("token budget: verifier stage ceiling "
                              "reached; deterministic gate only")
            break
        else:
            review = (f"## Task\n{task}\n\n## Plan\n"
                      f"{state.plan[:8000]}\n\n## Summary\n"
                      f"{state.summary[:6000]}\n\n## Evidence ledger\n"
                      f"{state.ledger.render_compact(3000)}")
            verdict = await agent(
                state, _conversation(VERIFIER, session, review),
                VERIFIER_TOOLS, budget.wrap_threshold("verify"),
                stage="verify")
            await session.log(f"verifier: {verdict[:1000]}")
            if verdict.strip("*_. \r\n\t").upper() in ("", "PASS"):
                break
        if not budget.can_start("fix", session.time_left()):
            break
        if state.tokens.stage_exhausted("fix"):
            await session.log("token budget: no fix round funded")
            break
        for line in verdict.splitlines():
            if line.strip():
                state.failures.record(line, stage=f"verify-{state.fix_round + 1}")
        state.fix_round += 1
        work.append({"role": "user", "content":
                     "A reviewer checked your deliverables and found these "
                     f"gaps:\n{verdict[:4000]}\n\nFix them "
                     "(record_evidence for any new number), then reply "
                     "with your updated summary."})
        fixed = await agent(state, work, WORKER_TOOLS + state.mcp_tools,
                            budget.wrap_threshold("fix"), final=True,
                            stage="fix", on_batch=on_batch)
        state.summary = fixed or state.summary
        await state.checkpoint(f"fix-{state.fix_round}")

    # Last resort: never finish with no grader-readable file. If
    # fix rounds/budget ran out with the gate still failing, write
    # the best deliverable the ledger supports instead of nothing.
    final_gaps = await checkpoint.deliverable_gaps(
        session, session.workdir, state.deliverables,
        baseline=state.baseline, require_contract=True)
    if final_gaps and state.deliverables:
        written = await checkpoint.write_fallback_deliverables(
            session, session.workdir, state.deliverables,
            plan=state.plan, summary=state.summary,
            ledger_entries=state.ledger.entries,
            baseline=state.baseline)
        if written:
            await session.log(
                "fallback deliverable written after fix rounds: "
                + ", ".join(written))
            state.failures.record(
                "fallback deliverable: " + "; ".join(final_gaps),
                stage="done", category="missing_deliverable")
    elif final_gaps:
        await session.log("done with unidentified deliverable: "
                          + "; ".join(final_gaps))

    await state.checkpoint("done")
    await session.log(state.failures.summary())
    await session.log(state.tokens.summary())
    final = state.summary or session.final_message
    if not final:
        final = ("Partial result: no worker summary was produced; "
                 "seeded partial deliverable(s) and checkpoint are "
                 "in the container.\n\n"
                 + state.ledger.render_compact(3000))
    return (f"{final}\n\nEvidence ledger: {len(state.ledger.entries)} "
            f"sourced numeric claims. {state.failures.summary()}. "
            f"{state.tokens.summary()}.")
