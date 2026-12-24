"""Unit tests for the deterministic harness components.

Run: .venv/bin/python -m unittest discover -s tests -v
No model, Docker, or network required.
"""

import asyncio
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import budget as budget_mod
import checkpoint
import clauses
import failures
import ledger as ledger_mod
import units


class TestUnits(unittest.TestCase):
    def test_convert_length(self):
        self.assertAlmostEqual(units.convert(1500, "mm", "m"), 1.5)
        self.assertAlmostEqual(units.convert(1, "ft", "in"), 12.0)

    def test_pressure_identity_mpa_n_per_mm2(self):
        self.assertAlmostEqual(units.convert(30, "MPa", "N/mm2"), 30.0)
        self.assertTrue(units.check("MPa", "kN/m2")["ok"])

    def test_dimension_mismatch_rejected(self):
        self.assertFalse(units.check("m", "s")["ok"])
        with self.assertRaises(ValueError):
            units.convert(1, "kg", "m")

    def test_compound_density_and_moment(self):
        self.assertEqual(units.dimension_of("kg/m3"),
                         units.dimension_of("g/L"))
        self.assertAlmostEqual(units.convert(2400, "kg/m3", "g/L"), 2400.0)
        self.assertAlmostEqual(units.convert(2400, "kg/m3", "g/cm3"), 2.4)
        self.assertTrue(units.check("kN*m", "kJ")["ok"])  # same dims

    def test_unknown_unit(self):
        with self.assertRaises(ValueError):
            units.parse_unit("furlong")

    def test_magnitude_warning(self):
        result = units.magnitude_check(5, "m", plausible_si=(100, 200))
        self.assertFalse(result["ok"])
        self.assertTrue(units.magnitude_check(150, "m",
                                              plausible_si=(100, 200))["ok"])

    def test_extract_quantities(self):
        found = units.extract_quantities(
            "capacity 245.5 kN at 30 MPa over 12 m, density 2400 kg/m3")
        self.assertEqual([q["unit"] for q in found],
                         ["kN", "MPa", "m", "kg/m^3"])
        self.assertAlmostEqual(found[0]["si_value"], 245500.0)


class TestLedger(unittest.TestCase):
    def setUp(self):
        self.ledger = ledger_mod.Ledger()
        self.ledger.add("column capacity", 245.5, "kN",
                        source="calc.py", locator="line 42",
                        method="computed")
        self.ledger.add("concrete strength", 30, "MPa",
                        source="brief.pdf", locator="clause 4.2",
                        method="clause")

    def test_unsourced_claim_refused(self):
        with self.assertRaises(ledger_mod.LedgerError):
            self.ledger.add("mystery", 99, "kN", source="")
        with self.assertRaises(ledger_mod.LedgerError):
            self.ledger.add("bad method", 1, "m", source="x",
                            method="guessed")

    def test_sourced_summary_passes(self):
        text = "Capacity is 245.5 kN with 30 MPa concrete."
        self.assertEqual(self.ledger.verify_text(text), [])

    def test_unit_equivalent_value_passes(self):
        # 245500 N == 245.5 kN in SI: rounding/unit change is fine.
        self.assertEqual(
            self.ledger.verify_text("Capacity is 245500 N."), [])

    def test_unsupported_quantity_rejected(self):
        violations = self.ledger.verify_text("Deflection is 18.2 mm.")
        self.assertEqual(len(violations), 1)
        self.assertIn("18.2", violations[0])

    def test_bare_number_gate_and_task_allowlist(self):
        task = "Design for a 500 seat hall."
        self.assertEqual(
            self.ledger.verify_text("Hall seats 500 people.", task), [])
        violations = self.ledger.verify_text("Utilisation is 87 overall.",
                                             task)
        self.assertEqual(len(violations), 1)

    def test_year_and_small_counts_not_gated(self):
        self.assertEqual(self.ledger.verify_text(
            "In 2026 we wrote 3 files."), [])

    def test_roundtrip(self):
        clone = ledger_mod.Ledger.from_dict(self.ledger.to_dict())
        self.assertEqual(len(clone.entries), 2)
        self.assertIn("E1", clone.render())


class TestClauses(unittest.TestCase):
    DOC = """# Design code excerpt

7.3.1 Cover to reinforcement
Minimum cover is 40 mm for exposure class XC2.

7.3.2 Crack width limits
The crack width shall not exceed 0.3 mm under quasi-permanent load.

8.1 Punching shear
Check punching at the basic control perimeter.
"""

    def setUp(self):
        self.index = clauses.ClauseIndex.from_texts(
            {"code.txt": self.DOC,
             "notes.md": "## Site notes\nSoil is clay, water table high."})

    def test_clause_number_lookup(self):
        hits = self.index.search("clause 7.3.2 crack width")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["clause"], "7.3.2")
        self.assertEqual(hits[0]["doc"], "code.txt")

    def test_keyword_lookup(self):
        hits = self.index.search("minimum cover reinforcement")
        self.assertEqual(hits[0]["clause"], "7.3.1")

    def test_no_match_render(self):
        self.assertIn("no clause", self.index.render("quantum tunnelling"))


class TestFailures(unittest.TestCase):
    def test_tag_wins(self):
        self.assertEqual(failures.classify("[unit_error] all good"),
                         "unit_error")

    def test_keyword_classify(self):
        self.assertEqual(
            failures.classify("wrong clause applied for cover"),
            "wrong_clause")
        self.assertEqual(
            failures.classify("unsupported claim 18.2 mm, no ledger entry"),
            "unsupported_claim")

    def test_counts_and_roundtrip(self):
        log = failures.FailureLog()
        log.record("[unit_error] mm vs m", stage="verify-1")
        log.record("missing deliverable report.pdf", stage="verify-1")
        log.record("[unit_error] kN vs N", stage="verify-2")
        self.assertEqual(log.counts()["unit_error"], 2)
        clone = failures.FailureLog.from_dict(log.to_dict())
        self.assertEqual(len(clone.records), 3)
        self.assertIn("unit_error=2", clone.summary())


class TestBudget(unittest.TestCase):
    def test_shares_adapt_to_total(self):
        short = budget_mod.Budget(900)
        normal = budget_mod.Budget(7200)
        long = budget_mod.Budget(6 * 3600)
        self.assertLess(short.plan_share, normal.plan_share)
        self.assertLess(long.plan_share, normal.plan_share)
        self.assertGreater(normal.check_share, long.check_share)

    def test_wrap_thresholds(self):
        b = budget_mod.Budget(3600)
        self.assertAlmostEqual(b.wrap_threshold("plan"), 3600 * 0.9)
        self.assertAlmostEqual(b.wrap_threshold("work"), 3600 * 0.25)
        self.assertAlmostEqual(b.wrap_threshold("verify"), 3600 * 0.125)

    def test_can_start_and_fix_rounds(self):
        b = budget_mod.Budget(3600)
        self.assertTrue(b.can_start("verify", 1800))
        self.assertFalse(b.can_start("verify", 500))
        self.assertEqual(b.fix_rounds_allowed(3600), 2)
        self.assertEqual(b.fix_rounds_allowed(400), 1)
        self.assertEqual(b.fix_rounds_allowed(100), 0)

    def test_escalation_modes(self):
        b = budget_mod.Budget(3600)
        self.assertEqual(b.mode(3000), "normal")
        self.assertEqual(b.mode(600), "conserve")
        self.assertEqual(b.mode(200), "wrap-up")
        self.assertIn("wrap up", b.escalation_note(200))

    def test_untimed(self):
        b = budget_mod.Budget(None)
        self.assertEqual(b.wrap_threshold("work"), 0.0)
        self.assertTrue(b.can_start("verify", None))
        self.assertEqual(b.fix_rounds_allowed(None), 2)


class FakeSession:
    """In-memory session double for checkpoint remote tests."""

    def __init__(self):
        self.files = {}

    async def write_file(self, path, data):
        self.files[path] = data if isinstance(data, str) else data.decode()
        return len(self.files[path])

    async def read_file(self, path):
        if path not in self.files:
            raise KeyError(path)
        return self.files[path].encode()


class TestCheckpoint(unittest.TestCase):
    def _state(self):
        led = ledger_mod.Ledger()
        led.add("capacity", 245.5, "kN", source="calc.py")
        return checkpoint.make_state(
            session_id="s1", stage="worked", plan="plan text",
            summary="summary text", fix_round=1, ledger=led.to_dict())

    def test_local_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cp.json")
            checkpoint.save_local(path, self._state())
            loaded = checkpoint.load_local(path)
            self.assertEqual(loaded["summary"], "summary text")
            self.assertIsNone(checkpoint.load_local(
                os.path.join(tmp, "missing.json")))

    def test_remote_roundtrip_and_resume_rule(self):
        session = FakeSession()
        state = self._state()
        asyncio.run(checkpoint.save_remote(session, "/app", state))
        self.assertIn("/app/.ple-harness/partial_summary.md", session.files)
        self.assertIn("245.5", session.files[
            "/app/.ple-harness/partial_summary.md"])
        loaded = asyncio.run(checkpoint.load_remote(session, "/app"))
        self.assertTrue(checkpoint.is_resumable(loaded, "s1"))
        self.assertFalse(checkpoint.is_resumable(loaded, "other-session"))
        self.assertFalse(checkpoint.is_resumable(None, "s1"))


class LoopSession(FakeSession):
    instruction = "Design a beam."
    workdir = "/app"
    session_id = "loop-1"
    mcp_servers = []
    final_message = ""

    def time_left(self):
        return 3600.0

    async def log(self, text):
        pass

    async def usage(self, *args):
        pass

    async def exec(self, command, timeout_sec=120):
        return {"exit_code": 0, "output": ""}


class TestLoopWiring(unittest.TestCase):
    def test_dispatch_local_tools(self):
        import harness
        state = harness.State(LoopSession())
        refused = asyncio.run(harness.dispatch(
            state, "record_evidence",
            {"claim": "x", "value": 1, "unit": "kN", "source": ""}))
        self.assertIn("error", refused)
        ok = asyncio.run(harness.dispatch(
            state, "record_evidence",
            {"claim": "capacity", "value": 245.5, "unit": "kN",
             "source": "calc.py", "locator": "line 42"}))
        self.assertIn("E1", ok)
        checked = asyncio.run(harness.dispatch(
            state, "check_units", {"lhs_unit": "MPa", "rhs_unit": "s"}))
        self.assertIn('"ok": false', checked)

    def test_gate_forces_fix_round_then_pass(self):
        import harness
        from unittest import mock
        calls = []

        async def fake_agent(state, messages, tools, wrap, final=False, **kw):
            calls.append(tools)
            if tools is harness.PLANNER_TOOLS:
                return "plan: write report.md"
            if tools is harness.VERIFIER_TOOLS:
                return "PASS"
            worker_calls = sum(1 for t in calls
                               if t is not harness.PLANNER_TOOLS
                               and t is not harness.VERIFIER_TOOLS)
            if worker_calls == 1:
                state.ledger.add("capacity", 245.5, "kN",
                                 source="calc.py", locator="line 42")
                # 18.2 mm has no ledger entry: gate must refuse done.
                return "Capacity 245.5 kN, deflection 18.2 mm."
            return "Capacity 245.5 kN."

        session = LoopSession()
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}), \
                mock.patch.object(harness, "agent", fake_agent):
            final = asyncio.run(harness.solve(session))
        self.assertIn("Capacity 245.5 kN.", final)
        self.assertIn("Evidence ledger: 1", final)
        self.assertIn("unsupported_claim=1", final)
        # planner, worker, fix worker, verifier = 4 agent calls
        self.assertEqual(len(calls), 4)
        self.assertIn("/app/.ple-harness/checkpoint.json", session.files)


if __name__ == "__main__":
    unittest.main()
