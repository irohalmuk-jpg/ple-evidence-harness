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

import json
import os
import posixpath
import re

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


async def seed_deliverables(session, workdir: str, paths: list[str],
                            plan: str = "",
                            ledger_entries: list[dict] | None = None,
                            refresh: set[str] | None = None) -> list[str]:
    """Write placeholders for missing deliverables; return seeded paths.

    ``refresh`` names placeholders we seeded earlier that may be
    rewritten with fresher ledger state; anything else that already
    exists (task stub or real worker output) is left untouched.
    Binary formats get a ``<path>.partial.md`` sidecar instead of a
    corrupt file at the deliverable path itself.
    """
    refresh = refresh or set()
    seeded: list[str] = []
    for path in paths[:MAX_SEED]:
        ext = path.rsplit(".", 1)[-1].lower()
        target = path + ".partial.md" if ext in _BINARY_EXTS else path
        full = (target if target.startswith("/")
                else posixpath.join(workdir, target))
        if target not in refresh:
            try:
                existing = await session.read_file(full)
            except Exception:
                existing = b""
            if existing.strip():
                continue  # never overwrite a stub or real output
        try:
            await session.write_file(
                full, placeholder_content(target, plan, ledger_entries))
        except Exception:
            continue  # seeding must never kill the run
        seeded.append(target)
    return seeded
