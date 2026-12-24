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
