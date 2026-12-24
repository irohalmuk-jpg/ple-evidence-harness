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
MAX_OUTPUT_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "32000"))
RESULT_CHARS = 20_000
RETRY_WAITS = (5, 15, 30, 60, 120)
MAX_NUDGES = 3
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
        self.plan = ""
        self.summary = ""
        self.fix_round = 0
        self.mcp_tools: list[dict] = []
        self.mcp_routes: dict[str, tuple[str, str]] = {}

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
READ = _tool("read_file", "Read a text file from the task container.",
             {"path": _STR}, ["path"])
WRITE = _tool("write_file", "Create or overwrite a file; parent folders are created.",
              {"path": _STR, "content": _STR}, ["path", "content"])
RECORD_EVIDENCE = _tool(
    "record_evidence",
    "Record a numeric claim in the evidence ledger BEFORE it appears in "
    "any deliverable or summary. Unsourced claims are refused and the "
    "final summary is gated against this ledger.",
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
    try:
        if name == "bash":
            result = await session.exec(str(args["command"]))
            return _clip(f"exit code {result.get('exit_code')}\n"
                         f"{result.get('output', '')}")
        if name == "read_file":
            return _clip((await session.read_file(str(args["path"])))
                         .decode("utf-8", "replace"))
        if name == "write_file":
            size = await session.write_file(str(args["path"]),
                                            str(args["content"]))
            return f"wrote {size} bytes to {args['path']}"
        if name == "record_evidence":
            entry_id = state.ledger.add(
                claim=args.get("claim", ""), value=args.get("value"),
                unit=args.get("unit", ""), source=args.get("source", ""),
                locator=args.get("locator", ""),
                method=args.get("method", "computed"))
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
PLANNER = """You plan an engineering task another engineer will carry out in a Linux container with no internet. Inspect the task files with your tools (bash starts in {workdir}); do not create or change files. Use lookup_clause to find the governing code clauses in the task documents and record_evidence for every given numeric datum (source = file, locator = page/clause/table). Then reply with the plan: each deliverable with exact path and format, required contents, data and method, clauses that govern it, and how to verify each key number."""

WORKER = """You are an expert engineer working in a Linux container with no internet; bash starts in {workdir}. Follow the plan, correcting it where the files show it is wrong. Rules that are enforced deterministically: (1) record_evidence for EVERY numeric claim before it appears in a deliverable or your summary, with source + locator -- unsourced numbers fail the final gate; (2) cite code clauses found via lookup_clause (document + clause id), never from memory; (3) run check_units on every derived quantity; (4) compute with code, not by hand; (5) write a first version of each deliverable early, then improve it, so a timeout still leaves a graded partial. Re-open each deliverable to check it. Finish by replying without a tool call: a short summary of each deliverable, its path, and the key results (only numbers already in the evidence ledger)."""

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


def _shorten(messages: list[dict]) -> bool:
    long = [n for n, m in enumerate(messages)
            if m.get("role") == "tool" and len(str(m.get("content", ""))) > 2000]
    if not long:
        return False
    for n in long[:max(1, len(long) // 2)]:
        messages[n]["content"] = (str(messages[n]["content"])[:1000]
                                  + "\n[... cut to save context]")
    return True


async def agent(state: State, messages: list[dict], tools: list[dict],
                wrap_remaining: float, final: bool = False) -> str:
    """Tool-calling loop until the model answers or the stage wraps up."""
    session = state.session
    client = get_client()
    nudges, head, waits = 0, "", iter(RETRY_WAITS)
    while True:
        left = session.time_left()
        wrap_up = left is not None and left < wrap_remaining
        if wrap_up and messages[-1:] != [WRAP_UP]:
            note = state.budget.escalation_note(left)
            messages.append({"role": "user", "content":
                             (note + " " if note else "") + WRAP_UP["content"]})
        timeout = None
        if left is not None:
            timeout = min(240.0, left) if wrap_up else max(1.0, left - wrap_remaining)
        try:
            reply = await asyncio.wait_for(
                client.chat.completions.create(
                    model=MODEL, messages=_marked(messages), tools=tools,
                    tool_choice="none" if wrap_up else "auto",
                    reasoning_effort=EFFORT,
                    max_completion_tokens=MAX_OUTPUT_TOKENS),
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
        if getattr(reply, "usage", None):
            details = getattr(reply.usage, "prompt_tokens_details", None)
            await session.usage(MODEL, reply.usage.prompt_tokens,
                                reply.usage.completion_tokens,
                                getattr(details, "cached_tokens", 0) or 0)
        message = reply.choices[0].message
        cut = reply.choices[0].finish_reason == "length"
        text = head + (message.content or "")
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
    task = session.instruction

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
        work = _conversation(
            WORKER, session,
            f"{task}\n\n## Plan\n{state.plan}\n\n## Previous summary\n"
            f"{state.summary}\n\nYou are resuming; fix gaps the reviewer "
            "raises and keep the evidence ledger complete.")
    else:
        state.plan = await agent(
            state, _conversation(PLANNER, session, task), PLANNER_TOOLS,
            budget.wrap_threshold("plan"))
        await session.log(f"plan: {state.plan[:1000]}")
        await state.checkpoint("planned")
        await discover_mcp(state)
        work = _conversation(WORKER, session,
                             f"{task}\n\n## Plan\n{state.plan}")
        state.summary = await agent(
            state, work, WORKER_TOOLS + state.mcp_tools,
            budget.wrap_threshold("work"), final=True)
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
        gaps: list[str] = []
        if _toggle("HARNESS_LEDGER_GATE"):
            gaps += state.ledger.verify_text(state.summary, task)
            gaps += [f"[unit_error] {w}"
                     for w in state.ledger.magnitude_warnings()]
        if gaps:
            verdict = "\n".join(f"{i}. {g}" for i, g in enumerate(gaps, 1))
            await session.log(f"deterministic gate refused done:\n{verdict[:1500]}")
        else:
            review = (f"## Task\n{task}\n\n## Plan\n{state.plan}\n\n"
                      f"## Summary\n{state.summary}\n\n## Evidence ledger\n"
                      f"{state.ledger.render()}")
            verdict = await agent(
                state, _conversation(VERIFIER, session, review),
                VERIFIER_TOOLS, budget.wrap_threshold("verify"))
            await session.log(f"verifier: {verdict[:1000]}")
            if verdict.strip("*_. \r\n\t").upper() in ("", "PASS"):
                break
        if not budget.can_start("fix", session.time_left()):
            break
        for line in verdict.splitlines():
            if line.strip():
                state.failures.record(line, stage=f"verify-{state.fix_round + 1}")
        state.fix_round += 1
        work.append({"role": "user", "content":
                     "A reviewer checked your deliverables and found these "
                     f"gaps:\n{verdict}\n\nFix them (record_evidence for any "
                     "new number), then reply with your updated summary."})
        fixed = await agent(state, work, WORKER_TOOLS + state.mcp_tools,
                            budget.wrap_threshold("fix"), final=True)
        state.summary = fixed or state.summary
        await state.checkpoint(f"fix-{state.fix_round}")

    await state.checkpoint("done")
    await session.log(state.failures.summary())
    final = state.summary or session.final_message
    return (f"{final}\n\nEvidence ledger: {len(state.ledger.entries)} "
            f"sourced numeric claims. {state.failures.summary()}.")
