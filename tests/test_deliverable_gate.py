"""Regression tests: artifacts run 51715786525 scored 0.

data-center-site-model: 46 steps, done, but submission/model.ifc was
still the task-provided stub -- it existed non-empty, so the old
existence/placeholder gate passed vacuously, and the final message
was "The brief was truncated. Let me read it in full." Each test pins
one fix: contract identified up front, unchanged stub refused,
no-contract refused, full brief indexed before planning, chunked
reads, last-25% write reserve, fallback deliverable from the ledger.
Fixtures invented locally; no model/network needed.
"""

import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import checkpoint
import clauses
import harness


class FakeSession:
    instruction = "Submit `submission/model.ifc`."
    workdir = "/app"
    session_id = "gate-1"
    mcp_servers = []
    limits = {}
    final_message = ""

    def __init__(self, files=None):
        self.files = dict(files or {})
        self.logs = []

    def time_left(self):
        return 3600.0

    async def log(self, text):
        self.logs.append(str(text))

    async def usage(self, *args):
        pass

    async def exec(self, command, timeout_sec=120):
        return {"exit_code": 0, "output": ""}

    async def write_file(self, path, data):
        self.files[path] = data if isinstance(data, str) else data.decode()
        return len(self.files[path])

    async def read_file(self, path):
        if path not in self.files:
            raise KeyError(path)
        return self.files[path].encode()


TASK = """# Design a campus

## Inputs
- `agent_view.json`: geometry and brief_document.
- `docs/ifc_contract.md`: conventions.
- `docs/example.ifc`: toy example.
- `submission/model.ifc`: a valid header and empty site.

## Expected output
Submit `submission/model.ifc`. The final grade uses the final file only.
"""

STUB = "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"
LEDGER = [{"id": "E1", "claim": "retention area", "value": 1758,
           "unit": "m2", "source": "brief", "locator": "clause 4.2"}]


class TestContract(unittest.TestCase):
    def test_expected_output_contract_excludes_inputs(self):
        self.assertEqual(checkpoint.deliverable_contract(TASK),
                         ["submission/model.ifc"])

    def test_write_verb_bare_filename(self):
        self.assertEqual(
            checkpoint.deliverable_contract(
                "Write a file hello.txt containing a greeting."),
            ["hello.txt"])

    def test_no_contract_is_empty_not_vacuous(self):
        self.assertEqual(checkpoint.deliverable_contract(
            "Think about engineering."), [])


class TestGate(unittest.TestCase):
    def test_unchanged_stub_refused_then_real_write_passes(self):
        session = FakeSession({"/app/submission/model.ifc": STUB})
        baseline = asyncio.run(checkpoint.snapshot_baseline(
            session, "/app", ["submission/model.ifc"]))
        gaps = asyncio.run(checkpoint.deliverable_gaps(
            session, "/app", ["submission/model.ifc"],
            baseline=baseline, require_contract=True))
        self.assertEqual(len(gaps), 1)
        self.assertIn("byte-identical", gaps[0])
        session.files["/app/submission/model.ifc"] = STUB + "#1=IFCBUILDING();\n"
        self.assertEqual(asyncio.run(checkpoint.deliverable_gaps(
            session, "/app", ["submission/model.ifc"],
            baseline=baseline, require_contract=True)), [])

    def test_no_contract_refused(self):
        gaps = asyncio.run(checkpoint.deliverable_gaps(
            FakeSession(), "/app", [], require_contract=True))
        self.assertEqual(len(gaps), 1)
        self.assertIn("no deliverable file was identified", gaps[0])

    def test_missing_file_refused(self):
        gaps = asyncio.run(checkpoint.deliverable_gaps(
            FakeSession(), "/app", ["output/report.md"],
            baseline={"output/report.md": None}, require_contract=True))
        self.assertIn("missing or empty", gaps[0])


class TestFallback(unittest.TestCase):
    def test_fallback_writes_ledger_over_unchanged_stub(self):
        session = FakeSession({"/app/submission/model.ifc": STUB})
        baseline = asyncio.run(checkpoint.snapshot_baseline(
            session, "/app", ["submission/model.ifc"]))
        written = asyncio.run(checkpoint.write_fallback_deliverables(
            session, "/app", ["submission/model.ifc"],
            plan="place halls", summary="partial",
            ledger_entries=LEDGER, baseline=baseline))
        self.assertEqual(written, ["submission/model.ifc"])
        content = session.files["/app/submission/model.ifc"]
        self.assertTrue(content.startswith("ISO-10303-21;"))
        self.assertIn("1758", content)
        self.assertFalse(checkpoint.is_placeholder(content))
        self.assertEqual(asyncio.run(checkpoint.deliverable_gaps(
            session, "/app", ["submission/model.ifc"],
            baseline=baseline, require_contract=True)), [])

    def test_fallback_never_touches_real_output(self):
        session = FakeSession({"/app/output/report.md": "# Real\nresults"})
        written = asyncio.run(checkpoint.write_fallback_deliverables(
            session, "/app", ["output/report.md"], ledger_entries=LEDGER))
        self.assertEqual(written, [])
        self.assertEqual(session.files["/app/output/report.md"],
                         "# Real\nresults")

    def test_fallback_creates_missing_markdown(self):
        session = FakeSession()
        written = asyncio.run(checkpoint.write_fallback_deliverables(
            session, "/app", ["output/report.md"],
            summary="did work", ledger_entries=LEDGER))
        self.assertEqual(written, ["output/report.md"])
        self.assertIn("did work", session.files["/app/output/report.md"])
        self.assertIn("1758", session.files["/app/output/report.md"])


class TestBriefAndReserve(unittest.TestCase):
    def test_brief_summary_lists_all_clauses(self):
        index = clauses.ClauseIndex.from_texts({
            "agent_view.json": '{"brief_document": "'
            + "4.2 Retention shall provide area.\\n" * 10
            + '7.3 Phasing shall stand alone.\\n"}',
            "docs/contract.md": "# Contract\n## Identity\nrules"})
        summary = index.brief_summary()
        self.assertIn("fully indexed", summary)
        self.assertIn("4.2", summary)
        self.assertIn("7.3", summary)

    def test_reserve_due_only_when_unwritten_and_75pct(self):
        self.assertFalse(harness.reserve_due(10, 60, 10, 240, True))
        self.assertTrue(harness.reserve_due(45, 60, 10, 240, True))
        self.assertTrue(harness.reserve_due(10, 60, 180, 240, True))
        self.assertTrue(harness.reserve_due(10, 60, 10, 240, True, token_fraction=0.45))
        self.assertFalse(harness.reserve_due(10, 60, 10, 240, True, token_fraction=0.2))
        self.assertFalse(harness.reserve_due(59, 60, 239, 240, False))

    def test_read_file_offset_chunks(self):
        session = FakeSession({"/app/brief.md": "A" * 3000 + "TAIL"})
        state = harness.State(session)
        first = asyncio.run(harness.dispatch(
            state, "read_file", {"path": "/app/brief.md",
                                 "max_chars": 1000}))
        self.assertIn("next offset=1000", first)
        rest = asyncio.run(harness.dispatch(
            state, "read_file", {"path": "/app/brief.md",
                                 "offset": 3000, "max_chars": 1000}))
        self.assertIn("TAIL", rest)

    def test_write_file_marks_contract_written(self):
        session = FakeSession()
        state = harness.State(session)
        state.deliverables = ["submission/model.ifc"]
        self.assertFalse(state.deliverable_written())
        asyncio.run(harness.dispatch(
            state, "write_file",
            {"path": "/app/submission/model.ifc", "content": STUB}))
        self.assertTrue(state.deliverable_written())
        self.assertIn("submission/model.ifc", state.contract_note())


if __name__ == "__main__":
    unittest.main()


class AbsoluteZipContractTest(unittest.TestCase):
    TASK = ("You are working in `/filesystem/task_x__blind`. write your "
            "deliverable to `/filesystem/task_x__blind/output/submission.zip`. "
            "Write a first COMPLETE version of `output/submission.zip` early.")

    def test_absolute_path_preserved(self):
        paths = checkpoint.deliverable_contract(self.TASK)
        self.assertIn("/filesystem/task_x__blind/output/submission.zip", paths)

    def test_fallback_zip_is_valid_zip(self):
        import io, zipfile
        data = checkpoint.fallback_content("output/submission.zip", "plan", "sum", [])
        self.assertIsInstance(data, bytes)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            self.assertEqual(zf.namelist(), ["DELIVERABLE.md"])
        self.assertTrue(checkpoint.is_placeholder(data))

class ContractPriorityTest(unittest.TestCase):
    def test_absolute_verb_path_not_crowded_out(self):
        inner = "\n".join(f"- file{i}.csv" for i in range(10))
        task = ("write your deliverable to `/filesystem/t/output/submission.zip`.\n"
                f"## Expected output\n{inner}\n")
        paths = checkpoint.deliverable_contract(task)
        self.assertEqual(paths[0], "/filesystem/t/output/submission.zip")


class BinaryFormatTest(unittest.TestCase):
    """26 Dec 2026: fallback wrote markdown into .docx/.xlsx/.pdf."""

    def test_fallback_binary_formats_are_real(self):
        for ext in ("docx", "xlsx", "pptx", "pdf"):
            data = checkpoint.fallback_content(
                f"out/report.{ext}", "plan", "summary",
                [{"id": "E1", "claim": "load", "value": 10,
                  "unit": "kN", "source": "brief", "locator": "p1"}])
            self.assertIsInstance(data, bytes, ext)
            self.assertIsNone(
                checkpoint.format_gap(f"out/report.{ext}", data), ext)

    def test_text_in_binary_extension_is_gap(self):
        for ext in ("docx", "xlsx", "pptx", "pdf", "zip"):
            self.assertIsNotNone(checkpoint.format_gap(
                f"out/report.{ext}", b"# markdown, not binary"), ext)

    def test_zip_with_invalid_inner_xlsx_is_gap(self):
        import io as _io
        import zipfile as _zf
        buf = _io.BytesIO()
        with _zf.ZipFile(buf, "w") as zf:
            zf.writestr("calc.xlsx", "# tiny fake spreadsheet")
            zf.writestr("design_basis.md", "real text")
        self.assertIsNotNone(checkpoint.format_gap(
            "output/submission.zip", buf.getvalue()))

    def test_zip_with_real_inner_files_passes(self):
        import io as _io
        import zipfile as _zf
        buf = _io.BytesIO()
        with _zf.ZipFile(buf, "w") as zf:
            zf.writestr("calc.xlsx",
                        checkpoint.xlsx_bytes("t", [["a", "1"]]))
            zf.writestr("memo.pdf", checkpoint.pdf_bytes("t", "body"))
        self.assertIsNone(checkpoint.format_gap(
            "output/submission.zip", buf.getvalue()))
