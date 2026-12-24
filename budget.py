"""Budget-aware stage allocation and escalation.

The plan/work/verify split adapts to the task's total time instead of
using one fixed ratio: short tasks cannot afford a long plan or a
second fix round, long tasks should spend the surplus on work rather
than on ever-longer planning. ``Budget`` answers, for each stage, the
remaining-seconds threshold at which that stage must wrap up, whether
a stage may still start, how many fix rounds the remaining time can
fund (hard cap 2), and an escalation mode (normal / conserve /
wrap-up) the prompts use to tighten behaviour as time runs down.
"""

from __future__ import annotations

MAX_FIX_ROUNDS = 2
WRAP_UP_SEC = 240.0


class Budget:
    def __init__(self, total_sec: float | None) -> None:
        self.total = float(total_sec) if total_sec else None
        if self.total is None:
            self.plan_share, self.check_share = 0.10, 0.25
        elif self.total < 1800:        # under 30 min: plan fast, verify lean
            self.plan_share, self.check_share = 0.08, 0.20
        elif self.total > 4 * 3600:    # over 4 h: surplus goes to work
            self.plan_share, self.check_share = 0.07, 0.20
        else:
            self.plan_share, self.check_share = 0.10, 0.25
        self.min_step = (120.0 if self.total is None
                         else min(120.0, max(20.0, self.total * 0.05)))

    # -- thresholds -----------------------------------------------------
    def wrap_threshold(self, stage: str) -> float:
        """Remaining seconds at which ``stage`` must wrap up (0=untimed)."""
        if self.total is None:
            return 0.0
        if stage == "plan":
            return self.total * (1.0 - self.plan_share)
        if stage == "work":
            return self.total * self.check_share
        if stage == "verify":
            return self.total * self.check_share / 2.0
        if stage == "fix":
            return min(WRAP_UP_SEC, self.total * 0.03)
        raise ValueError(f"unknown stage {stage!r}")

    def can_start(self, stage: str, remaining: float | None) -> bool:
        """True if a stage still gets at least ``min_step`` before wrap-up."""
        if remaining is None or self.total is None:
            return True
        return remaining - self.wrap_threshold(stage) >= self.min_step

    # -- escalation -------------------------------------------------------
    def mode(self, remaining: float | None) -> str:
        if remaining is None or not self.total:
            return "normal"
        fraction = remaining / self.total
        if fraction > 0.25:
            return "normal"
        if fraction > 0.10:
            return "conserve"
        return "wrap-up"

    def escalation_note(self, remaining: float | None) -> str:
        mode = self.mode(remaining)
        if mode == "normal":
            return ""
        if mode == "conserve":
            return ("Time budget: conserve. Prefer finishing deliverables "
                    "over exploring alternatives; keep tool output small.")
        return ("Time budget: wrap up now. Write the best deliverable you "
                "have, record its key numbers in the evidence ledger, and "
                "reply with the summary.")

    def fix_rounds_allowed(self, remaining: float | None) -> int:
        """Fix rounds the remaining time can fund, capped at 2."""
        if remaining is None or not self.total:
            return MAX_FIX_ROUNDS
        fraction = remaining / self.total
        if fraction > 0.18:
            return MAX_FIX_ROUNDS
        if fraction > 0.08:
            return 1
        return 0

    def allocation_table(self) -> str:
        if self.total is None:
            return "budget: untimed task (plan 10%, check reserve 25% nominal)"
        hours = self.total / 3600.0
        return (f"budget: total {self.total:.0f}s ({hours:.2f}h), "
                f"plan {self.plan_share:.0%}, work until "
                f"{self.check_share:.0%} remains, verify until "
                f"{self.check_share / 2:.1%} remains, "
                f"max {MAX_FIX_ROUNDS} fix rounds, min step "
                f"{self.min_step:.0f}s")
