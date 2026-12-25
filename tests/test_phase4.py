"""Phase-4 regression tests: the phase-3 subset-run failures.

Planner looped on duplicate record_evidence, clause index found 0
documents (brief inside agent_view.json), prompts hit 25-28k
tokens/call, the 200k cap died in the planner, and no deliverable was
ever written. Each test here pins one fix. Fixtures are invented
locally; no gated dataset content. No model/network needed.

Run: .venv/bin/python -m unittest discover -s tests -v
"""

import asyncio
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import budget as budget_mod
import checkpoint
import clauses
import harness
import ledger as ledger_mod


class FakeSession:
    instruction = "Write output/report.md for the hall."
    workdir = "/app"
    session_id = "phase4-1"
    mcp_servers = []
    limits = {}
    final_message = ""

    def __init__(self):
        self.files = {}
        self.logs = []
        self.exec_calls = 0

    def time_left(self):
        return 3600.0

    async def log(self, text):
        self.logs.append(str(text))

    async def usage(self, *args):
        pass

    async def exec(self, command, timeout_sec=120):
        self.exec_calls += 1
        self.last_command = command
        return {"exit_code": 0, "output": getattr(self, "exec_output", "")}

    async def write_file(self, path, data):
        self.files[path] = data if isinstance(data, str) else data.decode()
        return len(self.files[path])

    async def read_file(self, path):
        if path not in self.files:
            raise KeyError(path)
        return self.files[path].encode()


def reply(content=None, tool_calls=None, usage=(100, 50)):
    calls = []
    for i, (name, args) in enumerate(tool_calls or []):
        calls.append({"id": f"c{i}", "type": "function",
                      "function": {"name": name,
                                   "arguments": json.dumps(args)}})
    turn = {"role": "assistant", "content": content}
    if calls:
        turn["tool_calls"] = calls
    message = SimpleNamespace(
        content=content, tool_calls=calls or None,
        model_dump=lambda exclude_none=True: dict(turn))
    return SimpleNamespace(
        choices=[SimpleNamespace(
            message=message,
            finish_reason="tool_calls" if calls else "stop")],
        usage=SimpleNamespace(prompt_tokens=usage[0],
                              completion_tokens=usage[1],
                              prompt_tokens_details=None))


class FakeClient:
    """Scripted model: handler(kwargs, call_no) -> reply."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

        async def create(**kw):
            self.calls.append(kw)
            return self.handler(kw, len(self.calls))

        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=create))


def run_agent(state, handler, stage="plan", tools=None):
    client = FakeClient(handler)
    messages = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "task"}]
    with mock.patch.object(harness, "get_client", lambda: client):
        text = asyncio.run(harness.agent(
            state, messages, tools or harness.PLANNER_TOOLS, 0.0,
            stage=stage))
    return text, client, messages


EVIDENCE = ("record_evidence",
            {"claim": "noise limit", "value": 55, "unit": "dB",
             "source": "brief.json", "locator": "clause 4.2"})


class TestPlannerHardLimits(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        self.state = harness.State(self.session)
        self.state.tokens = budget_mod.TokenBudget(10_000_000)

    def test_call_limit_forces_transition_and_dedupes(self):
        def handler(kw, n):
            if kw["tool_choice"] == "none":
                return reply(content="partial plan from what I have")
            return reply(tool_calls=[EVIDENCE] * 3)

        with mock.patch.dict(os.environ,
                             {"HARNESS_PLAN_MAX_CALLS": "3"}):
            text, client, _ = run_agent(self.state, handler)
        self.assertEqual(text, "partial plan from what I have")
        self.assertEqual(len(client.calls), 4)  # 3 explore + 1 wrap-up
        self.assertEqual(client.calls[-1]["tool_choice"], "none")
        # 9 identical record_evidence attempts -> 1 ledger entry.
        self.assertEqual(len(self.state.ledger.entries), 1)
        self.assertTrue(any("forced transition" in log
                            for log in self.session.logs))

    def test_tool_call_limit_counts_every_tool(self):
        def handler(kw, n):
            if kw["tool_choice"] == "none":
                return reply(content="plan")
            return reply(tool_calls=[("bash", {"command": "ls"})] * 4)

        with mock.patch.dict(os.environ,
                             {"HARNESS_PLAN_MAX_TOOL_CALLS": "5",
                              "HARNESS_PLAN_MAX_CALLS": "50"}):
            text, client, messages = run_agent(self.state, handler)
        self.assertEqual(text, "plan")
        self.assertEqual(self.session.exec_calls, 5)
        refused = [m for m in messages if m.get("role") == "tool"
                   and "tool-call limit" in str(m["content"])]
        self.assertTrue(refused)

    def test_stage_token_ceiling_forces_transition_before_global(self):
        self.state.tokens = budget_mod.TokenBudget(10_000)  # plan cap 1500

        def handler(kw, n):
            if kw["tool_choice"] == "none":
                return reply(content="plan on budget", usage=(1000, 100))
            return reply(tool_calls=[EVIDENCE], usage=(1000, 100))

        text, client, _ = run_agent(self.state, handler)
        self.assertEqual(text, "plan on budget")
        # 1 explore call, then the stage ceiling cannot fund another
        # explore call at the estimated prompt size -> wrap-up.
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(client.calls[-1]["tool_choice"], "none")
        self.assertLessEqual(self.state.tokens.spent, 10_000)
        # Wrap-up output was capped by remaining budget, not default.
        self.assertLessEqual(client.calls[-1]["max_completion_tokens"],
                             2500)

    def test_unaffordable_budget_makes_no_call(self):
        self.state.tokens = budget_mod.TokenBudget(200)

        def handler(kw, n):  # pragma: no cover - must not be called
            raise AssertionError("model called with no budget")

        text, client, _ = run_agent(self.state, handler, tools=[])
        self.assertEqual(text, "")
        self.assertEqual(len(client.calls), 0)


class TestTokenBudget(unittest.TestCase):
    def test_cumulative_caps_roll_forward(self):
        tokens = budget_mod.TokenBudget(100_000)
        self.assertEqual(tokens.stage_cap("plan"), 15_000)
        tokens.record("plan", 4_000, 1_000)
        self.assertFalse(tokens.stage_exhausted("plan"))
        # Unspent planner budget is available to the worker.
        self.assertEqual(tokens.stage_remaining("work"), 70_000)
        tokens.record("work", 70_000, 0)
        self.assertTrue(tokens.stage_exhausted("work"))
        self.assertFalse(tokens.stage_exhausted("verify"))

    def test_affordable_output_stage_vs_final(self):
        tokens = budget_mod.TokenBudget(100_000)
        tokens.record("plan", 14_000, 0)
        self.assertEqual(tokens.affordable_output("plan", 500, 4000),
                         500)
        # A final wrap-up may use the global remainder.
        self.assertEqual(
            tokens.affordable_output("plan", 500, 4000, final=True),
            4000)

    def test_from_limits_precedence(self):
        with mock.patch.dict(os.environ,
                             {"HARNESS_TOKEN_BUDGET": "12345"}):
            self.assertEqual(
                budget_mod.TokenBudget.from_limits(
                    {"token_budget": 999}).total, 12345)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HARNESS_TOKEN_BUDGET", None)
            self.assertEqual(
                budget_mod.TokenBudget.from_limits(
                    {"token_budget": 999}).total, 999)
            self.assertEqual(
                budget_mod.TokenBudget.from_limits({}).total,
                budget_mod.DEFAULT_TOKEN_BUDGET)


class TestLedgerDedupe(unittest.TestCase):
    def test_duplicate_merged_locator_appended(self):
        ledger = ledger_mod.Ledger()
        first, created = ledger.add_entry(
            "Noise limit", 55, "dB", source="brief.json",
            locator="clause 4.2")
        again, created2 = ledger.add_entry(
            "noise  limit!", 55, "dB", source="brief.json",
            locator="table 3")
        self.assertTrue(created)
        self.assertFalse(created2)
        self.assertEqual(first, again)
        self.assertEqual(len(ledger.entries), 1)
        self.assertIn("table 3", ledger.entries[0]["locator"])

    def test_different_value_or_source_not_duplicate(self):
        ledger = ledger_mod.Ledger()
        ledger.add("limit", 55, "dB", source="a.json")
        ledger.add("limit", 60, "dB", source="a.json")
        ledger.add("limit", 55, "dB", source="b.json")
        self.assertEqual(len(ledger.entries), 3)

    def test_dispatch_duplicate_message_is_short(self):
        state = harness.State(FakeSession())
        args = {"claim": "limit", "value": 55, "unit": "dB",
                "source": "a.json", "locator": "clause 1"}
        asyncio.run(harness.dispatch(state, "record_evidence", args))
        dup = asyncio.run(harness.dispatch(state, "record_evidence",
                                           args))
        self.assertIn("duplicate of E1", dup)
        self.assertIn("Do not record it again", dup)
        self.assertLess(len(dup), 90)

    def test_render_compact_capped(self):
        ledger = ledger_mod.Ledger()
        for i in range(60):
            ledger.add(f"claim number {i} with a fairly long name",
                       i + 1, "m", source="brief.json",
                       locator=f"clause {i}")
        compact = ledger.render_compact(1000)
        self.assertLessEqual(len(compact), 1100)
        self.assertIn("more entries", compact)
        self.assertLess(len(compact), len(ledger.render()) // 2)


BRIEF = {
    "id": "demo1",
    "protocol": {"deliverable": "output/report.md"},
    "program": [{"id": "hall", "min_area_m2": 4500,
                 "sound_power_db": 83.5}],
    "brief_document": (
        "# Design brief\n\n"
        "4.2 Noise limits\n"
        "The sound level at any receptor shall not exceed the limit "
        "in Table 3 during night operation. " + "Detail. " * 40 + "\n\n"
        "5.1 Setbacks\n"
        "Buildings shall be set back from the parcel boundary. "
        + "Detail. " * 40),
}


class TestJsonClauseIndex(unittest.TestCase):
    def setUp(self):
        self.index = clauses.ClauseIndex.from_texts(
            {"agent_view.json": json.dumps(BRIEF),
             "notes.md": "## Site notes\nSoil is clay."})

    def test_brief_text_indexed_with_pointer_and_clause(self):
        hits = self.index.search("noise limit receptor night")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["doc"], "agent_view.json#/brief_document")
        self.assertEqual(hits[0]["clause"], "4.2")
        self.assertEqual(len(self.index.documents), 2)

    def test_scalar_leaves_searchable_with_pointer(self):
        hits = self.index.search("sound power db hall")
        self.assertTrue(hits)
        self.assertIn("/program/0/sound_power_db", hits[0]["snippet"])
        self.assertIn("83.5", hits[0]["snippet"])

    def test_invalid_json_falls_back_to_text(self):
        index = clauses.ClauseIndex.from_texts(
            {"broken.json": "{not json, cover 40 mm clause 7.3"})
        self.assertTrue(index.chunks)
        self.assertTrue(index.search("cover mm"))

    def test_build_from_session_relative_paths(self):
        session = FakeSession()
        session.exec_output = "./agent_view.json\n./notes.md\n"
        session.files["/app/agent_view.json"] = json.dumps(BRIEF)
        session.files["/app/notes.md"] = "## Notes\nClay soil."
        index = clauses.ClauseIndex()
        summary = asyncio.run(index.build_from_session(session, "/app"))
        self.assertIn("2 documents", summary)
        self.assertGreater(len(index.chunks), 0)
        self.assertIn("find .", session.last_command)
        self.assertTrue(index.search("setback parcel boundary"))


class TestEarlyDeliverable(unittest.TestCase):
    def test_extract_paths(self):
        paths = checkpoint.extract_deliverable_paths(
            "Write `output/report.md`, data/results.csv and "
            "submission/model.ifc; ignore .ple-harness/checkpoint.json",
            "also summary.json")
        self.assertEqual(paths, ["output/report.md", "data/results.csv",
                                 "submission/model.ifc", "summary.json"])

    def test_seed_never_overwrites_and_formats_valid(self):
        session = FakeSession()
        session.files["/app/submission/model.ifc"] = "STUB-KEEP-ME"
        paths = ["output/report.md", "data.json", "results.csv",
                 "submission/model.ifc", "report.pdf"]
        seeded = asyncio.run(checkpoint.seed_deliverables(
            session, "/app", paths, "the plan",
            [{"id": "E1", "claim": "limit", "value": 55, "unit": "dB",
              "source": "brief.json", "locator": "4.2"}]))
        self.assertEqual(session.files["/app/submission/model.ifc"],
                         "STUB-KEEP-ME")
        self.assertNotIn("submission/model.ifc", seeded)
        self.assertIn("Partial deliverable",
                      session.files["/app/output/report.md"])
        parsed = json.loads(session.files["/app/data.json"])
        self.assertEqual(parsed["evidence"][0]["value"], 55)
        self.assertTrue(session.files["/app/results.csv"].startswith(
            "id,claim,value"))
        # Binary format: sidecar, no corrupt file at the real path.
        self.assertNotIn("/app/report.pdf", session.files)
        self.assertIn("/app/report.pdf.partial.md", session.files)

    def test_refresh_only_own_placeholder(self):
        session = FakeSession()
        asyncio.run(checkpoint.seed_deliverables(
            session, "/app", ["output/report.md"], "plan v1", []))
        # Refresh with fresher ledger state rewrites our placeholder.
        asyncio.run(checkpoint.seed_deliverables(
            session, "/app", ["output/report.md"], "plan v2", [],
            refresh={"output/report.md"}))
        self.assertIn("plan v2", session.files["/app/output/report.md"])
        # Without refresh (worker wrote real output) it is untouched.
        session.files["/app/output/report.md"] = "REAL OUTPUT"
        asyncio.run(checkpoint.seed_deliverables(
            session, "/app", ["output/report.md"], "plan v3", []))
        self.assertEqual(session.files["/app/output/report.md"],
                         "REAL OUTPUT")

    def test_refresh_never_overwrites_real_output(self):
        # Smoke regression: worker wrote via bash, so the path stayed
        # in the seeded/refresh set; checkpoint refresh must still
        # leave real content alone, even at checkpoint("done").
        session = FakeSession()
        asyncio.run(checkpoint.seed_deliverables(
            session, "/app", ["hello.txt"], "plan", []))
        session.files["/app/hello.txt"] = "Hello, world!\n"
        seeded = asyncio.run(checkpoint.seed_deliverables(
            session, "/app", ["hello.txt"], "plan v2", [],
            refresh={"hello.txt"}))
        self.assertEqual(session.files["/app/hello.txt"],
                         "Hello, world!\n")
        self.assertNotIn("hello.txt", seeded)

    def test_deliverable_gaps_placeholder_missing_real(self):
        session = FakeSession()
        asyncio.run(checkpoint.seed_deliverables(
            session, "/app", ["hello.txt"], "plan", []))
        gaps = asyncio.run(checkpoint.deliverable_gaps(
            session, "/app", ["hello.txt", "gone.md"]))
        self.assertEqual(len(gaps), 2)
        self.assertTrue(all("missing_deliverable" in g for g in gaps))
        session.files["/app/hello.txt"] = "Hello, world!\n"
        session.files["/app/gone.md"] = "# Real report\n"
        self.assertEqual(asyncio.run(checkpoint.deliverable_gaps(
            session, "/app", ["hello.txt", "gone.md"])), [])
        self.assertTrue(checkpoint.is_placeholder(
            checkpoint.placeholder_content("hello.txt", "plan", [])))
        self.assertFalse(checkpoint.is_placeholder("Hello, world!\n"))


class TestPromptCompaction(unittest.TestCase):
    def _history(self, tool_chars=20_000, rounds=11):
        messages = [{"role": "system", "content": "sys"},
                    {"role": "user", "content": "task"}]
        for i in range(rounds):
            messages.append({
                "role": "assistant", "content": None,
                "tool_calls": [{"id": f"c{i}", "type": "function",
                                "function": {
                                    "name": "write_file",
                                    "arguments": json.dumps(
                                        {"content": "x" * 9000})}}]})
            messages.append({"role": "tool", "tool_call_id": f"c{i}",
                             "content": "y" * tool_chars})
        return messages

    def test_phase3_sized_history_compacts_far_below_25k(self):
        messages = self._history()
        before = harness.estimate_prompt_tokens(messages)
        self.assertGreater(before, 25_000)  # phase-3 prompt size
        self.assertTrue(harness._compact(messages))
        after = harness.estimate_prompt_tokens(messages)
        self.assertLess(after, 12_000)
        # Newest tool result survives fuller than the oldest.
        tools = [m for m in messages if m["role"] == "tool"]
        self.assertGreater(len(tools[-1]["content"]),
                           len(tools[0]["content"]))

    def test_clip_and_old_args_stubbed(self):
        self.assertLessEqual(len(harness._clip("z" * 50_000)),
                             harness.RESULT_CHARS + 60)
        messages = self._history(rounds=3)
        harness._compact(messages)
        args = messages[2]["tool_calls"][0]["function"]["arguments"]
        self.assertEqual(json.loads(args), {"_trimmed": True})


class TestSolveIntegration(unittest.TestCase):
    def test_partial_plan_seeds_deliverable_before_worker(self):
        session = FakeSession()
        seen = {}

        async def fake_agent(state, messages, tools, wrap, final=False,
                             **kw):
            if kw.get("stage") == "plan":
                return ""  # planner budget died with no plan text
            if kw.get("stage") == "verify":
                return "PASS"
            seen["seeded_before_worker"] = (
                "/app/output/report.md" in session.files)
            seen["plan"] = state.plan
            return "Wrote output/report.md."

        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test"}), \
                mock.patch.object(harness, "agent", fake_agent):
            final = asyncio.run(harness.solve(session))
        self.assertTrue(seen["seeded_before_worker"])
        self.assertIn("Partial plan", seen["plan"])
        self.assertIn("tokens:", final)

    def test_done_refused_while_deliverable_is_placeholder(self):
        # Kit smoke regression: worker claims done, hello.txt still
        # holds the seeded placeholder. The deterministic gate must
        # force a fix round instead of accepting done/verifier PASS.
        session = FakeSession()
        session.instruction = "Write hello.txt containing a greeting."
        stages = []

        async def fake_agent(state, messages, tools, wrap, final=False,
                             **kw):
            stage = kw.get("stage")
            stages.append(stage)
            if stage == "plan":
                return ("Plan: write hello.txt with the greeting. "
                        "Verify by re-opening hello.txt. " * 4)
            if stage == "fix":
                session.files["/app/hello.txt"] = "Hello, world!\n"
                return "Fixed: hello.txt now holds the greeting."
            if stage == "verify":
                return "PASS"
            return "Done, hello.txt written."  # work: writes nothing

        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test"}), \
                mock.patch.object(harness, "agent", fake_agent):
            asyncio.run(harness.solve(session))
        self.assertIn("fix", stages)
        self.assertEqual(session.files["/app/hello.txt"],
                         "Hello, world!\n")
        # Verifier only ran after the fix, never on the placeholder.
        self.assertLess(stages.index("fix"), stages.index("verify"))


if __name__ == "__main__":
    unittest.main()
