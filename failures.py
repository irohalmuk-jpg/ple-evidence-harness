"""Failure taxonomy: categorise every gap the verifier finds.

Each verifier gap, deterministic-gate violation, tool error, and
timeout is recorded under one category. The counts are logged at the
end of the run and stored in the checkpoint, which is what makes a
dev-set failure breakdown (and per-feature ablation) possible instead
of anecdotal: if ``unit_error`` dominates, the unit checker earns its
keep; if ``wrong_clause`` dominates, clause lookup does.
"""

from __future__ import annotations

import re

CATEGORIES: dict[str, dict] = {
    "misread_callout": {
        "description": "Misread a drawing callout, table value, or given datum",
        "keywords": ("callout", "misread", "wrong value from", "table value",
                     "given data", "transcription"),
    },
    "wrong_clause": {
        "description": "Applied the wrong code clause, or cited one not in the task documents",
        "keywords": ("clause", "section", "code requirement", "standard requires",
                     "not in the documents", "citation"),
    },
    "unit_error": {
        "description": "Unit conversion, dimension, or order-of-magnitude error",
        "keywords": ("unit", "dimension", "magnitude", "conversion", "mm vs",
                     "prefix slip", "inconsistent"),
    },
    "unsupported_claim": {
        "description": "Numeric claim with no recorded evidence source",
        "keywords": ("unsupported", "no evidence", "ledger", "no source",
                     "unsourced", "bare number"),
    },
    "arithmetic": {
        "description": "Calculation mistake with correct inputs and method",
        "keywords": ("arithmetic", "recomputed", "calculation error",
                     "does not match", "sum", "total is wrong"),
    },
    "missing_deliverable": {
        "description": "Required file/part absent, wrong path, or wrong format",
        "keywords": ("missing", "absent", "not found", "wrong path",
                     "format", "no file", "incomplete section"),
    },
    "premature_stop": {
        "description": "Stopped before finishing the required scope",
        "keywords": ("unfinished", "stopped", "partial", "not attempted",
                     "left blank", "todo"),
    },
    "tool_error": {
        "description": "Tool/exec failure inside the task container",
        "keywords": ("exit code", "traceback", "command failed", "tool error",
                     "permission denied"),
    },
    "timeout": {
        "description": "Ran out of task time or a step budget",
        "keywords": ("timeout", "time is up", "deadline", "wrap-up", "wrap up"),
    },
    "other": {"description": "Anything else", "keywords": ()},
}

_TAG = re.compile(r"\[([a-z_]+)\]")


def classify(text: str) -> str:
    """Best-fit category for a gap description.

    An explicit ``[category]`` tag (the verifier is prompted to emit
    one) wins; otherwise keyword scoring decides, defaulting to
    ``other``.
    """
    lowered = (text or "").lower()
    tag = _TAG.search(lowered)
    if tag and tag.group(1) in CATEGORIES:
        return tag.group(1)
    best, best_score = "other", 0
    for name, spec in CATEGORIES.items():
        score = sum(1 for word in spec["keywords"] if word in lowered)
        if score > best_score:
            best, best_score = name, score
    return best


class FailureLog:
    def __init__(self) -> None:
        self.records: list[dict] = []

    def record(self, text: str, stage: str = "",
               category: str | None = None) -> str:
        category = category if category in CATEGORIES else classify(text)
        self.records.append({"category": category, "stage": stage,
                             "detail": str(text)[:500]})
        return category

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for record in self.records:
            out[record["category"]] = out.get(record["category"], 0) + 1
        return dict(sorted(out.items(), key=lambda kv: -kv[1]))

    def summary(self) -> str:
        if not self.records:
            return "failure taxonomy: no failures recorded"
        parts = ", ".join(f"{name}={count}"
                          for name, count in self.counts().items())
        return f"failure taxonomy: {parts} (total {len(self.records)})"

    def to_dict(self) -> dict:
        return {"records": self.records, "counts": self.counts()}

    @classmethod
    def from_dict(cls, data: dict) -> "FailureLog":
        log = cls()
        for record in (data or {}).get("records", []):
            if isinstance(record, dict) and record.get("category") in CATEGORIES:
                log.records.append(record)
        return log
