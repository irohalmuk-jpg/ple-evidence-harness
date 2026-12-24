"""Evidence ledger: every numeric claim needs a recorded source.

The planner/worker records each number that will appear in a
deliverable with ``Ledger.add(...)`` -- value, unit, source file,
locator (page / clause / table), and how it was obtained. Before the
harness may finish, ``Ledger.verify_text(summary, task_text)`` scans
the worker's summary deterministically:

- a ``number + unit`` quantity with no ledger entry of the same
  dimension and (within rounding tolerance) the same SI value is a
  violation -- the verifier stage refuses it and sends a fix round;
- a bare number >= 10 that is neither in the ledger nor already
  present in the task instruction (given data is its own source) and
  is not a year is likewise a violation;
- entries recorded without a source are rejected at ``add`` time, so
  an unsourced claim cannot enter the ledger at all.

This turns "cite your sources" from a prompt suggestion into a gate.
"""

from __future__ import annotations

import json
import re

import units

_NUMBER = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?(?:[eE][+-]?\d+)?(?![\w])")
METHODS = ("given", "computed", "clause", "measured", "lookup")


class LedgerError(ValueError):
    """Raised when an entry is incomplete or unsourced."""


class Ledger:
    def __init__(self) -> None:
        self.entries: list[dict] = []

    # -- recording ----------------------------------------------------
    @staticmethod
    def _norm(text: str) -> str:
        return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()

    def _duplicate_of(self, claim: str, si_value: float, dims: tuple,
                      source: str, locator: str) -> dict | None:
        """Existing entry for the same claim+value+source, if any.

        Phase-3 failure: the planner recorded the same claim 3-4 times,
        burning a model call each time. Same normalised claim, same SI
        value/dimension and same source is the same evidence whatever
        locator wording the model invents on the repeat.
        """
        want_claim, want_source = self._norm(claim), self._norm(source)
        for entry in self.entries:
            if (self._norm(entry["claim"]) == want_claim
                    and tuple(entry["dims"]) == tuple(dims)
                    and self._norm(entry["source"]) == want_source
                    and abs(entry["si_value"] - si_value)
                    <= max(abs(si_value), 1e-300) * 1e-9):
                return entry
        return None

    def add(self, claim: str, value: float, unit: str = "",
            source: str = "", locator: str = "",
            method: str = "computed") -> str:
        """Record one numeric claim; returns its id (``E1``, ``E2``...).

        Raises ``LedgerError`` if the claim has no source, the method
        is unknown, or the unit does not parse. Duplicates return the
        existing id (see ``add_entry`` to tell them apart).
        """
        return self.add_entry(claim, value, unit, source, locator,
                              method)[0]

    def add_entry(self, claim: str, value: float, unit: str = "",
                  source: str = "", locator: str = "",
                  method: str = "computed") -> tuple[str, bool]:
        """Like ``add`` but returns ``(id, created)``.

        A repeat of the same claim+value+source is merged into the
        existing entry (a new locator is appended to it) and reported
        with ``created=False`` so the caller can tell the model, in one
        short line, to stop re-recording it.
        """
        if not str(claim).strip():
            raise LedgerError("claim text is empty")
        if not str(source).strip():
            raise LedgerError(
                "refused: numeric claim without a source. Give the file "
                "(and page/clause/table in locator) the number came from, "
                "or the computation script that produced it.")
        if method not in METHODS:
            raise LedgerError(f"method must be one of {METHODS}, got {method!r}")
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            raise LedgerError(f"value is not a number: {value!r}") from None
        unit = (unit or "").strip()
        try:
            factor, dims = units.parse_unit(unit)
        except ValueError as exc:
            raise LedgerError(str(exc)) from None
        existing = self._duplicate_of(claim, numeric * factor, dims,
                                      source, locator)
        if existing is not None:
            new_locator = str(locator).strip()
            if (new_locator
                    and self._norm(new_locator)
                    not in self._norm(existing["locator"])):
                existing["locator"] = (
                    f"{existing['locator']}; {new_locator}"
                    if existing["locator"] else new_locator)
            return existing["id"], False
        entry = {
            "id": f"E{len(self.entries) + 1}",
            "claim": str(claim).strip(),
            "value": numeric,
            "unit": unit,
            "si_value": numeric * factor,
            "dims": list(dims),
            "source": str(source).strip(),
            "locator": str(locator).strip(),
            "method": method,
        }
        self.entries.append(entry)
        return entry["id"], True

    # -- verification ---------------------------------------------------
    def _matches_quantity(self, quantity: dict, rel_tol: float) -> dict | None:
        for entry in self.entries:
            if tuple(entry["dims"]) != quantity["dims"]:
                continue
            a, b = entry["si_value"], quantity["si_value"]
            scale = max(abs(a), abs(b), 1e-300)
            if abs(a - b) / scale <= rel_tol:
                return entry
        return None

    def _matches_bare(self, value: float, rel_tol: float) -> bool:
        for entry in self.entries:
            for candidate in (entry["value"], entry["si_value"]):
                scale = max(abs(candidate), abs(value), 1e-300)
                if abs(candidate - value) / scale <= rel_tol:
                    return True
        return False

    def verify_text(self, text: str, task_text: str = "",
                    rel_tol: float = 0.01) -> list[str]:
        """Violations: numeric claims in ``text`` with no ledger entry.

        Numbers already present in ``task_text`` count as given data.
        Years (1900-2100) and small counts (< 10) are not gated.
        """
        violations: list[str] = []
        quantities = units.extract_quantities(text)
        for quantity in quantities:
            if self._matches_quantity(quantity, rel_tol) is None:
                violations.append(
                    f"unsupported claim {quantity['raw'].strip()!r}: no "
                    "evidence-ledger entry with that value/dimension. "
                    "Record it with record_evidence (source + locator) "
                    "or correct/remove it.")
        # Bare numbers: strip the quantities first so their digits are
        # not double-counted.
        stripped = text
        for quantity in quantities:
            stripped = stripped.replace(quantity["raw"], " ", 1)
        given = set()
        for match in _NUMBER.finditer(task_text or ""):
            try:
                given.add(float(match.group(0).replace(",", "")))
            except ValueError:
                pass
        seen: set[float] = set()
        for match in _NUMBER.finditer(stripped):
            try:
                value = float(match.group(0).replace(",", ""))
            except ValueError:
                continue
            if abs(value) < 10 or value in seen:
                continue
            seen.add(value)
            if 1900 <= value <= 2100 and value == int(value):
                continue  # a year, not an engineering claim
            if any(abs(value - g) <= max(abs(g), 1.0) * rel_tol for g in given):
                continue
            if not self._matches_bare(value, rel_tol):
                violations.append(
                    f"unsupported bare number {match.group(0)!r}: not in "
                    "the evidence ledger and not given in the task. "
                    "Record it with record_evidence or remove it.")
        return violations

    def magnitude_warnings(self) -> list[str]:
        warnings = []
        for entry in self.entries:
            result = units.magnitude_check(entry["value"], entry["unit"])
            for warning in result["warnings"]:
                warnings.append(f"{entry['id']} ({entry['claim']}): {warning}")
        return warnings

    # -- rendering / persistence ---------------------------------------
    def render(self) -> str:
        if not self.entries:
            return "(evidence ledger is empty)"
        lines = ["| id | claim | value | source | locator | method |",
                 "|---|---|---|---|---|---|"]
        for e in self.entries:
            lines.append(
                f"| {e['id']} | {e['claim']} | {e['value']:g} {e['unit']} "
                f"| {e['source']} | {e['locator']} | {e['method']} |")
        return "\n".join(lines)

    def render_compact(self, max_chars: int = 3000) -> str:
        """One short line per entry, hard-capped, for model prompts.

        The full table is for checkpoints; resending it verbatim every
        verifier/fix call was part of the phase-3 prompt bloat
        (25-28k prompt tokens per call).
        """
        if not self.entries:
            return "(evidence ledger is empty)"
        lines = []
        for e in self.entries:
            claim = " ".join(str(e["claim"]).split())[:70]
            where = " ".join(
                f"{e['source']} {e['locator']}".split())[:80]
            lines.append(f"{e['id']}: {claim} = {e['value']:g} "
                         f"{e['unit']} [{where}]")
        out, used = [], 0
        for i, line in enumerate(lines):
            if used + len(line) + 1 > max_chars and out:
                out.append(f"(+{len(lines) - i} more entries, "
                           f"{lines[i].split(':')[0]}.."
                           f"{lines[-1].split(':')[0]}, in checkpoint)")
                break
            out.append(line)
            used += len(line) + 1
        return "\n".join(out)

    def to_dict(self) -> dict:
        return {"entries": self.entries}

    @classmethod
    def from_dict(cls, data: dict) -> "Ledger":
        ledger = cls()
        for entry in (data or {}).get("entries", []):
            if not (isinstance(entry, dict) and "value" in entry):
                continue
            # Drop duplicates a pre-dedupe checkpoint may carry.
            if ledger._duplicate_of(
                    entry.get("claim", ""), entry.get("si_value", 0),
                    tuple(entry.get("dims") or ()),
                    entry.get("source", ""),
                    entry.get("locator", "")) is None:
                ledger.entries.append(entry)
        return ledger

    def to_json(self) -> str:
        return json.dumps(self.to_dict())
