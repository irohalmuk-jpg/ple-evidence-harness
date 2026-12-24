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

import os

MAX_FIX_ROUNDS = 2
WRAP_UP_SEC = 240.0

# Cumulative token ceilings per stage, as a fraction of the task token
# budget. Cumulative (not per-stage buckets) so tokens the planner does
# not spend roll forward to the worker, while the planner can never
# eat the worker/verifier share: phase-3 subset run burned a 200k cap
# in 11 planner calls and never reached the worker.
TOKEN_STAGE_CAPS = {"plan": 0.15, "work": 0.75, "verify": 0.85,
                    "fix": 1.00}
# Hard per-task token budget when neither the evaluator limits nor the
# environment say otherwise. Deliberately finite: an unbounded budget
# is how a looping planner converts quota into nothing. Override with
# HARNESS_TOKEN_BUDGET (0 disables, not recommended).
DEFAULT_TOKEN_BUDGET = 800_000


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


class TokenBudget:
    """Hard token budget per task with per-stage cumulative ceilings.

    ``record`` is fed every model call's usage (prompt + completion,
    gross -- cached prompt tokens still count against most quotas and
    against the cost axis). ``stage_exhausted`` tells the agent loop to
    force a transition to the next stage *before* the global cap is
    hit; ``affordable_output`` caps a single call's completion so one
    call cannot overshoot the remaining budget by its full allowance.
    """

    def __init__(self, total: int | None = None) -> None:
        self.total = (DEFAULT_TOKEN_BUDGET if total is None
                      else max(0, int(total)))
        self.spent = 0
        self.by_stage: dict[str, int] = {}
        self.calls: dict[str, int] = {}

    @classmethod
    def from_limits(cls, limits: dict | None) -> "TokenBudget":
        """Env wins, then evaluator limits, then the finite default."""
        env = os.environ.get("HARNESS_TOKEN_BUDGET")
        if env:
            return cls(_env_int("HARNESS_TOKEN_BUDGET",
                                DEFAULT_TOKEN_BUDGET))
        for key in ("token_budget", "max_tokens", "token_cap",
                    "agent_token_budget"):
            value = (limits or {}).get(key)
            if isinstance(value, (int, float)) and value > 0:
                return cls(int(value))
        return cls()

    @property
    def enabled(self) -> bool:
        return self.total > 0

    def record(self, stage: str, prompt_tokens: int,
               completion_tokens: int) -> int:
        used = max(0, int(prompt_tokens or 0)) + max(
            0, int(completion_tokens or 0))
        self.spent += used
        self.by_stage[stage] = self.by_stage.get(stage, 0) + used
        self.calls[stage] = self.calls.get(stage, 0) + 1
        return used

    def stage_cap(self, stage: str) -> int:
        if not self.enabled:
            return 0
        return int(self.total * TOKEN_STAGE_CAPS.get(stage, 1.0))

    def stage_exhausted(self, stage: str) -> bool:
        """True when cumulative spend reached this stage's ceiling."""
        return self.enabled and self.spent >= self.stage_cap(stage)

    def stage_remaining(self, stage: str) -> int:
        if not self.enabled:
            return 1 << 62
        return max(0, self.stage_cap(stage) - self.spent)

    def remaining(self) -> int:
        if not self.enabled:
            return 1 << 62
        return max(0, self.total - self.spent)

    def affordable_output(self, stage: str, est_prompt_tokens: int,
                          wanted: int, final: bool = False) -> int:
        """Completion cap for the next call; 0 = do not make the call.

        A non-final call must fit inside its stage ceiling (that is
        what forces the transition); a final wrap-up call may use the
        global remainder so a stage can always land its answer if any
        budget is left at all.
        """
        if not self.enabled:
            return wanted
        room = (self.remaining() if final
                else self.stage_remaining(stage))
        return max(0, min(wanted, room - max(0, est_prompt_tokens)))

    def table(self) -> str:
        if not self.enabled:
            return "token budget: disabled (HARNESS_TOKEN_BUDGET=0)"
        caps = ", ".join(
            f"{stage}<= {self.stage_cap(stage):,}"
            for stage in ("plan", "work", "verify", "fix"))
        return (f"token budget: {self.total:,} gross, cumulative stage "
                f"ceilings {caps}; spent {self.spent:,}")

    def summary(self) -> str:
        parts = [f"{stage} {self.by_stage.get(stage, 0):,} tok/"
                 f"{self.calls.get(stage, 0)} calls"
                 for stage in ("plan", "work", "verify", "fix")
                 if self.calls.get(stage)]
        return ("tokens: " + (", ".join(parts) or "none")
                + f"; total {self.spent:,}"
                + (f"/{self.total:,}" if self.enabled else ""))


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
