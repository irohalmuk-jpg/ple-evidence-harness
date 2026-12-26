"""Checkpoint / resume with a partial deliverable.

After every stage the harness persists its state -- plan, worker
summary, evidence ledger, failure log, fix-round count -- as JSON,
both locally (when a path is configured) and inside the task
container at ``<workdir>/.ple-harness/checkpoint.json`` next to a
human-readable ``partial_summary.md``. If the process is restarted or
the connection drops and the evaluator reconnects for the same
session, ``load_remote`` restores the state and the loop resumes at
verification instead of replanning from zero; if time simply runs
out, the partial summary already in the container is graded.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import posixpath
import re
import zipfile

REMOTE_DIR = ".ple-harness"
STATE_KEYS = ("session_id", "stage", "plan", "summary", "fix_round",
               "ledger", "failures")


def make_state(session_id: str = "", stage: str = "init", plan: str = "",
               summary: str = "", fix_round: int = 0,
               ledger: dict | None = None,
               failures: dict | None = None) -> dict:
    return {"session_id": session_id, "stage": stage, "plan": plan,
            "summary": summary, "fix_round": fix_round,
            "ledger": ledger or {"entries": []},
            "failures": failures or {"records": [], "counts": {}}}


def is_resumable(state: dict | None, session_id: str) -> bool:
    """A checkpoint resumes only for its own session with a plan+summary."""
    return bool(state and state.get("session_id") == session_id
                and state.get("plan") and state.get("summary"))


def save_local(path: str, state: dict) -> None:
    """Atomic local write (tmp file + rename)."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    os.replace(tmp, path)


def load_local(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def partial_markdown(state: dict) -> str:
    lines = ["# Partial deliverable summary (checkpoint)",
             f"Stage reached: {state.get('stage', '?')}",
             f"Fix rounds used: {state.get('fix_round', 0)}", "",
             "## Summary so far", state.get("summary") or "(none yet)", "",
             "## Plan", state.get("plan") or "(none yet)"]
    entries = (state.get("ledger") or {}).get("entries", [])
    if entries:
        lines += ["", "## Evidence ledger"]
        for e in entries:
            lines.append(f"- {e.get('id')}: {e.get('claim')} = "
                         f"{e.get('value')} {e.get('unit')} "
                         f"[{e.get('source')} {e.get('locator')}]")
    return "\n".join(lines) + "\n"


async def save_remote(session, workdir: str, state: dict) -> None:
    """Write checkpoint JSON + partial summary into the task container."""
    base = posixpath.join(workdir, REMOTE_DIR)
    await session.write_file(posixpath.join(base, "checkpoint.json"),
                             json.dumps(state))
    await session.write_file(posixpath.join(base, "partial_summary.md"),
                             partial_markdown(state))


async def load_remote(session, workdir: str) -> dict | None:
    try:
        raw = await session.read_file(
            posixpath.join(workdir, REMOTE_DIR, "checkpoint.json"))
    except Exception:
        return None
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


# ------------------------------------------------- early deliverable seed
# Phase-3 failure: the deliverable was never written, so the grader
# scored the empty stub 0. The harness now seeds a structured partial
# deliverable at the start of the work stage (and refreshes it while
# the worker runs) so a timeout/budget stop still leaves a file in the
# required place and format. Existing files are NEVER overwritten --
# a task-provided stub may be more valid than our placeholder.
DELIVERABLE_EXTS = ("md", "txt", "csv", "json", "ifc", "html", "xml",
                    "xlsx", "pdf", "zip", "docx", "pptx", "step")
_BINARY_EXTS = {"xlsx", "pdf", "zip", "docx", "pptx"}
_PATH_RE = re.compile(
    r"(?<![\w./-])((?:/?[\w.-]+/)*[\w.-]+\.(?:"
    + "|".join(DELIVERABLE_EXTS) + r"))(?![\w])", re.IGNORECASE)
MAX_SEED = 8


def extract_deliverable_paths(*texts: str) -> list[str]:
    """Deliverable-looking paths mentioned in plan/task, in order."""
    seen: list[str] = []
    for text in texts:
        for match in _PATH_RE.finditer(text or ""):
            path = match.group(1).strip("`'\".,;:()[]")
            if ("ple-harness" in path or path in seen
                    or path.startswith(("http", "www."))):
                continue
            seen.append(path)
            if len(seen) >= MAX_SEED:
                return seen
    return seen


def placeholder_content(path: str, plan: str = "",
                        ledger_entries: list[dict] | None = None) -> str:
    """Structured partial deliverable for ``path``'s format."""
    ext = path.rsplit(".", 1)[-1].lower()
    entries = ledger_entries or []
    if ext == "json":
        return json.dumps({
            "status": "partial checkpoint - work in progress",
            "plan": (plan or "")[:4000],
            "evidence": [
                {"id": e.get("id"), "claim": e.get("claim"),
                 "value": e.get("value"), "unit": e.get("unit"),
                 "source": e.get("source"),
                 "locator": e.get("locator")} for e in entries],
            "results": {},
        }, indent=2) + "\n"
    if ext == "csv":
        lines = ["id,claim,value,unit,source,locator"]
        for e in entries:
            cells = [str(e.get(k, "")).replace(",", ";")
                     for k in ("id", "claim", "value", "unit",
                               "source", "locator")]
            lines.append(",".join(cells))
        return "\n".join(lines) + "\n"
    if ext in ("ifc", "step"):
        return ("ISO-10303-21;\nHEADER;\n"
                "FILE_DESCRIPTION(('partial checkpoint'),'2;1');\n"
                "FILE_NAME('partial','',(''),(''),"
                "'ple-evidence-harness','','');\n"
                "FILE_SCHEMA(('IFC4'));\nENDSEC;\nDATA;\n"
                "#1=IFCPROJECT('0000000000000000000000',$,'Partial "
                "checkpoint',$,$,$,$,$,$);\nENDSEC;\n"
                "END-ISO-10303-21;\n")
    if ext in ("html", "xml"):
        body = (plan or "(plan pending)").replace("&", "&amp;").replace(
            "<", "&lt;")
        return (f"<!DOCTYPE html>\n<html><head><title>Partial "
                f"deliverable</title></head><body>\n<h1>Partial "
                f"checkpoint - work in progress</h1>\n<pre>{body}"
                f"</pre>\n</body></html>\n")
    lines = ["# Partial deliverable (checkpoint - work in progress)",
             "", "## Plan", (plan or "(plan pending)")[:6000], "",
             "## Results", "(to be completed by the worker)", "",
             "## Evidence ledger"]
    if entries:
        for e in entries:
            lines.append(f"- {e.get('id')}: {e.get('claim')} = "
                         f"{e.get('value')} {e.get('unit')} "
                         f"[{e.get('source')} {e.get('locator')}]")
    else:
        lines.append("(no evidence recorded yet)")
    return "\n".join(lines) + "\n"


_PLACEHOLDER_MARKERS = (
    "partial deliverable (checkpoint",
    "partial checkpoint - work in progress",
    '"status": "partial checkpoint',
    "(to be completed by the worker)",
    "file_description(('partial checkpoint')",
    "'partial checkpoint'",
)


def is_placeholder(content) -> bool:
    """True when ``content`` is our seeded checkpoint placeholder.

    The smoke run (25 Dec 2026) finished with hello.txt still holding
    the placeholder: the worker never overwrote it, and a checkpoint
    refresh could also overwrite real content written via bash (the
    write_file tool was the only path that un-seeded a path). Content
    inspection, not bookkeeping, decides what may be refreshed and
    what may be called done.
    """
    if isinstance(content, bytes) and content[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                names = zf.namelist()
                if names == ["DELIVERABLE.md"]:
                    inner = zf.read(names[0]).decode("utf-8", "replace")
                    return is_placeholder(inner)
        except Exception:
            return False
        return False
    if isinstance(content, bytes):
        content = content.decode("utf-8", "replace")
    text = (content or "").strip()
    if not text:
        return False
    low = text.lower()
    if any(marker in low for marker in _PLACEHOLDER_MARKERS):
        return True
    # CSV placeholder: header only, or header + ledger rows with the
    # exact seeded header and no other columns.
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if lines and lines[0].strip() == "id,claim,value,unit,source,locator":
        # Header-only only: a seeded CSV with ledger rows is
        # indistinguishable from real output, so never claim it.
        return len(lines) <= 1
    return False


# ------------------------------------------------- binary deliverables
# Measured 26 Dec 2026: 17 zero-scoring artifacts included .docx/.xlsx/
# .pdf files that were plain markdown text (488-1,681 bytes, `file` =
# ASCII text) written by the fallback, plus tiny invalid .xlsx inside
# submission zips. Graders that parse OOXML/PDF read those as corrupt
# and score 0. The fallback must emit REAL binary formats (stdlib
# only: OOXML is a zip of XML; PDF is hand-written), and the done-gate
# must reject text-in-a-binary-extension so fix rounds repair it.

def _xesc(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _ooxml_zip(parts: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, body in parts.items():
            zf.writestr(name, body)
    return buf.getvalue()


def docx_bytes(title: str, body: str) -> bytes:
    paras = [title] + [ln for ln in body.splitlines()]
    xml_paras = "".join(
        f'<w:p><w:r><w:t xml:space="preserve">{_xesc(ln) or " "}</w:t>'
        f"</w:r></w:p>" for ln in paras[:400])
    return _ooxml_zip({
        "[Content_Types].xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/'
            '2006/content-types"><Default Extension="rels" ContentType='
            '"application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType='
            '"application/vnd.openxmlformats-officedocument.'
            'wordprocessingml.document.main+xml"/></Types>',
        "_rels/.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/'
            'package/2006/relationships"><Relationship Id="rId1" Type='
            '"http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>",
        "word/document.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/'
            f'wordprocessingml/2006/main"><w:body>{xml_paras}</w:body>'
            "</w:document>",
    })


def xlsx_bytes(title: str, rows: list[list[str]]) -> bytes:
    def cell(ref: str, val: str) -> str:
        return (f'<c r="{ref}" t="inlineStr"><is><t>{_xesc(val)}</t>'
                f"</is></c>")
    sheet_rows = []
    for r, row in enumerate([[title]] + rows, start=1):
        cells = "".join(
            cell(f"{chr(65 + min(c, 25))}{r}", str(v))
            for c, v in enumerate(row))
        sheet_rows.append(f'<row r="{r}">{cells}</row>')
    return _ooxml_zip({
        "[Content_Types].xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/'
            '2006/content-types"><Default Extension="rels" ContentType='
            '"application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType='
            '"application/vnd.openxmlformats-officedocument.'
            'spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType='
            '"application/vnd.openxmlformats-officedocument.'
            'spreadsheetml.worksheet+xml"/></Types>',
        "_rels/.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/'
            'package/2006/relationships"><Relationship Id="rId1" Type='
            '"http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        "xl/workbook.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main" xmlns:r="http://schemas.'
            'openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Deliverable" sheetId="1" r:id="rId1"/>'
            "</sheets></workbook>",
        "xl/_rels/workbook.xml.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/'
            'package/2006/relationships"><Relationship Id="rId1" Type='
            '"http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        "xl/worksheets/sheet1.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main"><sheetData>'
            + "".join(sheet_rows) + "</sheetData></worksheet>",
    })


def pptx_bytes(title: str, body: str) -> bytes:
    lines = [title] + body.splitlines()[:40]
    shapes = "".join(
        f'<p:sp><p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>'
        f"{_xesc(ln) or ' '}</a:t></a:r></a:p></p:txBody></p:sp>"
        for ln in lines)
    return _ooxml_zip({
        "[Content_Types].xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/'
            '2006/content-types"><Default Extension="rels" ContentType='
            '"application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/ppt/presentation.xml" ContentType='
            '"application/vnd.openxmlformats-officedocument.'
            'presentationml.presentation.main+xml"/>'
            '<Override PartName="/ppt/slides/slide1.xml" ContentType='
            '"application/vnd.openxmlformats-officedocument.'
            'presentationml.slide+xml"/></Types>',
        "_rels/.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/'
            'package/2006/relationships"><Relationship Id="rId1" Type='
            '"http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/officeDocument" Target="ppt/presentation.xml"/>'
            "</Relationships>",
        "ppt/presentation.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:presentation xmlns:p="http://schemas.openxmlformats.org/'
            'presentationml/2006/main" xmlns:r="http://schemas.'
            'openxmlformats.org/officeDocument/2006/relationships">'
            '<p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst>'
            "</p:presentation>",
        "ppt/_rels/presentation.xml.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/'
            'package/2006/relationships"><Relationship Id="rId1" Type='
            '"http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/slide" Target="slides/slide1.xml"/>'
            "</Relationships>",
        "ppt/slides/slide1.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/'
            'presentationml/2006/main" xmlns:a="http://schemas.'
            f'openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree>'
            f"{shapes}</p:spTree></p:cSld></p:sld>",
    })


def pdf_bytes(title: str, body: str) -> bytes:
    lines = [title, ""] + body.splitlines()
    stream_lines = []
    y = 800
    for ln in lines[:48]:
        safe = (ln[:110].replace("\\", " ").replace("(", " ")
                .replace(")", " "))
        stream_lines.append(f"BT /F1 10 Tf 40 {y} Td ({safe}) Tj ET")
        y -= 14
    stream = "\n".join(stream_lines).encode("utf-8", "replace")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 842] "
         b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"),
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n"
        + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    return bytes(out)


_OOXML_MARKERS = {"docx": "word/document.xml",
                  "xlsx": "xl/workbook.xml",
                  "pptx": "ppt/presentation.xml"}


def format_gap(path: str, content) -> str | None:
    """Gap string when a binary deliverable is not really that format."""
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    raw = content if isinstance(content, bytes) else \
        (content or "").encode("utf-8", "replace")
    if ext == "pdf":
        if not raw.startswith(b"%PDF-"):
            return (f"[invalid_format] {path} is not a real PDF "
                    "(no %PDF header); generate it with code, never "
                    "write markdown/text into a .pdf path")
        return None
    if ext in _OOXML_MARKERS or ext == "zip":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                names = zf.namelist()
                bad = zf.testzip()
                inner = {n: zf.read(n) for n in names
                         if n.rsplit(".", 1)[-1].lower()
                         in ("docx", "xlsx", "pptx", "pdf")}
        except Exception:
            return (f"[invalid_format] {path} is not a valid "
                    f"{ext} (not a readable zip); generate it with "
                    "code (python zipfile / openpyxl / python-docx), "
                    f"never write markdown/text into a .{ext} path")
        if bad:
            return f"[invalid_format] {path} zip entry {bad} is corrupt"
        marker = _OOXML_MARKERS.get(ext)
        if marker and marker not in names:
            return (f"[invalid_format] {path} is a zip but not a real "
                    f"{ext} (missing {marker}); generate it with code")
        if ext == "zip":
            for name, data in inner.items():
                gap = format_gap(name, data)
                if gap:
                    return (f"[invalid_format] inside {path}: {gap}")
    return None


async def deliverable_gaps(session, workdir: str,
                           paths: list[str],
                           baseline: dict | None = None,
                           require_contract: bool = False) -> list[str]:
    """Deterministic done-gate: deliverables must hold real content.

    Missing, empty, still-placeholder, or byte-identical to the
    task-provided stub snapshotted before work started are gaps that
    force a fix round; the model verifier's PASS cannot override
    them. With ``require_contract`` an unidentified deliverable is
    itself a gap -- the gate must never pass vacuously (artifacts
    run 51715786525 scored 0 exactly that way).
    """
    gaps: list[str] = []
    if require_contract and not paths:
        gaps.append(
            "[missing_deliverable] no deliverable file was identified "
            "from the task instruction; re-read the Expected output / "
            "submission requirements, write that file, and name its "
            "exact path in your summary")
    for path in paths[:MAX_SEED]:
        full = (path if path.startswith("/")
                else posixpath.join(workdir, path))
        try:
            existing = await session.read_file(full)
        except Exception:
            existing = b""
        if not existing.strip():
            gaps.append(
                f"[missing_deliverable] {path} is missing or empty; "
                "write the real deliverable content the task asks for")
        elif is_placeholder(existing):
            gaps.append(
                f"[missing_deliverable] {path} still contains only "
                "the harness checkpoint placeholder, not the content "
                "the task asks for; overwrite it with the real "
                "deliverable now")
        elif format_gap(path, existing):
            gaps.append(format_gap(path, existing))
        elif baseline and baseline.get(path) and \
                hashlib.sha256(existing).hexdigest() == baseline[path]:
            gaps.append(
                f"[missing_deliverable] {path} is byte-identical to "
                "the task-provided stub from before work started; "
                "the grader reads this file, so overwrite it with "
                "your actual deliverable now")
    return gaps


async def seed_deliverables(session, workdir: str, paths: list[str],
                            plan: str = "",
                            ledger_entries: list[dict] | None = None,
                            refresh: set[str] | None = None) -> list[str]:
    """Write placeholders for missing deliverables; return seeded paths.

    A placeholder is seeded only where the file is missing/empty, and
    refreshed only while its current content is still our placeholder.
    Real worker output -- however it was written, write_file or bash --
    and task stubs are NEVER overwritten, including at the final
    ``checkpoint("done")``. Binary formats get a ``<path>.partial.md``
    sidecar instead of a corrupt file at the deliverable path itself.
    """
    seeded: list[str] = []
    for path in paths[:MAX_SEED]:
        ext = path.rsplit(".", 1)[-1].lower()
        target = (path + ".partial.md" if ext in _BINARY_EXTS - {"zip"}
                  else path)
        full = (target if target.startswith("/")
                else posixpath.join(workdir, target))
        try:
            existing = await session.read_file(full)
        except Exception:
            existing = b""
        if existing.strip() and not is_placeholder(existing):
            continue  # never overwrite a stub or real output
        try:
            await session.write_file(
                full, fallback_content(target, plan, "", ledger_entries)
                if target.lower().endswith(".zip") else
                placeholder_content(target, plan, ledger_entries))
        except Exception:
            continue  # seeding must never kill the run
        seeded.append(target)
    return seeded


# ------------------------------------------------- deliverable contract
# Artifacts failure 25 Dec 2026 (data-center-site-model, score 0):
# the deliverable was submission/model.ifc, a task-provided stub that
# already existed non-empty, so the existence/placeholder gate passed
# vacuously while the worker never wrote it. The contract must be
# identified from the instruction BEFORE planning, snapshotted, and
# done refused while a contract file is byte-identical to its stub.

_INPUT_PREFIXES = ("docs/", "doc/", "inputs/", "input/", "examples/",
                   "example/")
_INPUT_NAMES = {"agent_view.json", "task.md", "readme.md",
                "oracle_client.py"}
_CONTRACT_VERBS = re.compile(
    r"(?:submit|deliver|write|create|produce|save|output|generate|"
    r"place|put)\b[^.\n]{0,80}?`?((?:/?[\w.-]+/)*[\w.-]+\.(?:"
    + "|".join(DELIVERABLE_EXTS) + r"))`?", re.IGNORECASE)
_OUTPUT_SECTION = re.compile(
    r"^#{1,4}\s*(?:expected output|deliverables?|outputs?|submission)\b"
    r"$(.*?)(?=^#{1,4}\s|\Z)", re.IGNORECASE | re.MULTILINE | re.DOTALL)


def _contract_ok(path: str) -> bool:
    low = path.lower().lstrip("./")
    return not (low.startswith(_INPUT_PREFIXES)
                or low.rsplit("/", 1)[-1] in _INPUT_NAMES
                or "ple-harness" in low or low.startswith(("http", "www.")))


def deliverable_contract(task: str) -> list[str]:
    """Explicit deliverable paths named by the task instruction.

    Priority: paths in an Expected-output/Deliverable section, then
    verb-bound paths (Submit/Write/Create `x`), then any path under
    submission/, output/ or files/. Input documents (docs/, briefs,
    examples) are never contract paths.
    """
    found: list[str] = []

    def add(path: str) -> None:
        path = path.strip("`'\".,;:()[]")
        if not path.startswith("/"):
            path = path.lstrip("./")
        if path and _contract_ok(path) and path not in found:
            found.append(path)

    # Verb-bound paths first: the explicit "write your deliverable
    # to /abs/path" is the grader contract; an Expected-output
    # section listing many inner files must not crowd it out of
    # MAX_SEED (cooling-water-flush-plan, 25 Dec 2026).
    for match in _CONTRACT_VERBS.finditer(task or ""):
        add(match.group(1))
    for section in _OUTPUT_SECTION.finditer(task or ""):
        for path in extract_deliverable_paths(section.group(1)):
            add(path)
    for path in extract_deliverable_paths(task or ""):
        if path.lower().lstrip("./").startswith(
                ("submission/", "output/", "outputs/", "files/")):
            add(path)
    return found[:MAX_SEED]


def _full(workdir: str, path: str) -> str:
    return path if path.startswith("/") else posixpath.join(workdir, path)


async def snapshot_baseline(session, workdir: str,
                            paths: list[str]) -> dict:
    """Hash contract files before work starts (None = did not exist)."""
    baseline = {}
    for path in paths[:MAX_SEED]:
        try:
            raw = await session.read_file(_full(workdir, path))
        except Exception:
            baseline[path] = None
        else:
            baseline[path] = hashlib.sha256(raw).hexdigest()
    return baseline


def fallback_content(path: str, plan: str = "", summary: str = "",
                     ledger_entries: list[dict] | None = None,
                     existing: bytes = b"") -> str:
    """Best-effort deliverable from plan/summary/ledger, never empty.

    Last resort after fix rounds: a graded partial beats no file.
    Format-aware; an existing IFC/STEP stub keeps its valid header
    and gains a STEP comment with the evidence instead of corrupt
    markdown at a .ifc path.
    """
    ext = path.rsplit(".", 1)[-1].lower()
    entries = ledger_entries or []
    if ext == "zip":
        inner = ("# Partial deliverable (checkpoint - work in progress)\n\n"
                 f"## Summary\n{summary or '(no worker summary yet)'}\n\n"
                 f"## Plan\n{(plan or '(no plan)')[:6000]}\n")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("DELIVERABLE.md", inner)
        return buf.getvalue()
    evidence = "\n".join(
        f"- {e.get('id')}: {e.get('claim')} = {e.get('value')} "
        f"{e.get('unit')} [{e.get('source')} {e.get('locator')}]"
        for e in entries) or "(no evidence recorded)"
    if ext in ("ifc", "step"):
        stub = existing.decode("utf-8", "replace").strip()
        note = ("/* Best-effort fallback deliverable written by the "
                "harness after fix rounds; design incomplete.\n"
                f"Summary: {(summary or '')[:2000]}\n"
                f"Evidence:\n{evidence}\n*/\n")
        return (stub + "\n" + note) if stub else placeholder_content(
            path, plan, entries) + note
    if ext == "json":
        return json.dumps({
            "status": "best-effort fallback deliverable",
            "summary": summary or "",
            "plan": (plan or "")[:4000],
            "evidence": [
                {"id": e.get("id"), "claim": e.get("claim"),
                 "value": e.get("value"), "unit": e.get("unit"),
                 "source": e.get("source"),
                 "locator": e.get("locator")} for e in entries],
            "results": {},
        }, indent=2) + "\n"
    if ext == "csv":
        lines = ["id,claim,value,unit,source,locator"]
        for e in entries:
            lines.append(",".join(
                str(e.get(k, "")).replace(",", ";")
                for k in ("id", "claim", "value", "unit",
                          "source", "locator")))
        if len(lines) == 1:
            lines.append("fallback,best-effort deliverable,,,,")
        return "\n".join(lines) + "\n"
    if ext in ("docx", "pptx", "pdf", "xlsx"):
        title = "Best-effort deliverable (harness fallback)"
        body = (f"Written after fix rounds so the grader reads a real "
                f"file instead of nothing. Work is incomplete.\n\n"
                f"Summary\n{summary or '(no worker summary)'}\n\n"
                f"Plan\n{(plan or '(no plan)')[:6000]}\n\n"
                f"Evidence ledger\n{evidence}\n")
        if ext == "docx":
            return docx_bytes(title, body)
        if ext == "pptx":
            return pptx_bytes(title, body)
        if ext == "pdf":
            return pdf_bytes(title, body)
        rows = [["summary", summary or ""], ["plan", (plan or "")[:2000]]]
        rows += [[str(e.get(k, "")) for k in
                  ("id", "claim", "value", "unit", "source", "locator")]
                 for e in entries]
        return xlsx_bytes(title, rows)
    return ("# Best-effort deliverable (harness fallback)\n\n"
            "Written after fix rounds so the grader reads a real "
            "file instead of nothing. Work is incomplete.\n\n"
            f"## Summary\n{summary or '(no worker summary)'}\n\n"
            f"## Plan\n{(plan or '(no plan)')[:6000]}\n\n"
            f"## Evidence ledger\n{evidence}\n")


async def write_fallback_deliverables(
        session, workdir: str, paths: list[str], plan: str = "",
        summary: str = "", ledger_entries: list[dict] | None = None,
        baseline: dict | None = None) -> list[str]:
    """Write fallback content where the gate still fails. Returns paths."""
    written = []
    for path in paths[:MAX_SEED]:
        try:
            existing = await session.read_file(_full(workdir, path))
        except Exception:
            existing = b""
        unchanged = bool(baseline and baseline.get(path) and existing
                         and hashlib.sha256(existing).hexdigest()
                         == baseline[path])
        if existing.strip() and not is_placeholder(existing) \
                and not unchanged:
            continue  # real worker output: never touch
        try:
            await session.write_file(
                _full(workdir, path),
                fallback_content(path, plan, summary, ledger_entries,
                                 existing))
        except Exception:
            continue
        written.append(path)
    return written
