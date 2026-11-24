"""Token rationing for a box whose whole day is one shared GB10.

Why a ration instead of "run until it stops"
--------------------------------------------
The product promise is a first working version inside 24 hours on a DGX Spark that is *also* hosting
the Qwen 3.8 server the whole time. That is a budget problem, not a willpower problem: the device
does a measured ~45 tok/s for one stream while its memory controller is feeding resident weights, so
a day of wall clock affords a finite number of completion tokens — roughly two million, not an
unlimited supply. Two facts follow, and both are enforced here:

* **The run must not discover mid-feature that it is out of inference.** A session that cannot
  finish is worse than one never started: it leaves half-written files and a feature with a burned
  attempt. So the broker asks `allow(estimate)` *before* convening billed work, and a refusal names
  the number it refused on.
* **Unbilled work is the reserve.** Free oracles (offline scan, measure, asset audit) cost CPU on the
  ten X925 cores the inference stream is not using, so when the ration is tight the loop does not
  slow down, it *changes shape*: more free verification per billed session, and the sessions it does
  spend go on the spine rather than on a polish question.

The numbers are read from the host when they can be (`Calibration`'s measured `inference_tokens_per_s`)
and stated as assumptions when they cannot — a ration derived from an unmeasured guess is labelled as
such in `basis`, because a budget nobody measured is a rumour with a decimal point.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("gamebuilder.budget")

#: Share of the day the loop may spend on inference when nothing has been measured yet. Chosen so a
#: full day of wall clock cannot leave the box with no completions and no work done.
DEFAULT_INFERENCE_SHARE = 0.45
#: Used when the endpoint has never been timed: deliberately below what the Spark actually does
#: (~45 tok/s measured), so an unmeasured box gets a *smaller* plan than it can afford rather than
#: a bigger one. Optimistic defaults are how unattended loops get caught out at 4 a.m.
FALLBACK_TOKENS_PER_S = 25.0
DAY_S = 24 * 3600.0


@dataclass
class Ration:
    """The per-run allowance, and the record of what it bought.

    `tokens_per_day` of 0 means *derive it from the box*: measured throughput × wall-clock day × the
    inference share. An explicit number is an operator's override and is honoured exactly.
    """

    tokens_per_day: int = 0
    tokens_per_feature: int = 0            # 0 → derived: day / 12 (a feature is a twelfth of a day)
    inference_share: float = DEFAULT_INFERENCE_SHARE
    day_s: float = DAY_S
    spent: int = 0
    by_oracle: dict[str, int] = field(default_factory=dict)
    by_feature: dict[str, int] = field(default_factory=dict)
    refused: int = 0
    basis: str = ""
    day_started: float = 0.0

    def __post_init__(self) -> None:
        """`day_started` stays 0.0 until somebody who owns a clock stamps it.

        Stamping it here from `time.time()` was the bug: whoever decides whether the day rolled over
        is `TokenBudget` (and every test that injects a clock), and a wall-clock stamp arriving
        through a monotonic or fake clock makes the rollover branch unreachable — a ration that never
        rolls over is a ration that stops allowing anything at hour 25.
        """

    # ------------------------------------------------------------------ derivation
    def plan(self, tokens_per_s: float | None = None) -> tuple[int, str]:
        """(day allowance, the sentence that says where it came from)."""
        if self.tokens_per_day:
            return int(self.tokens_per_day), f"operator-set {self.tokens_per_day:,} tokens/day"
        rate = float(tokens_per_s) if tokens_per_s and tokens_per_s > 0 else FALLBACK_TOKENS_PER_S
        share = min(0.8, max(0.05, float(self.inference_share)))
        total = int(rate * self.day_s * share)
        src = "measured" if tokens_per_s and tokens_per_s > 0 else "unmeasured: assumed"
        return total, (f"{rate:.0f} tok/s × {self.day_s / 3600:.0f} h × {share:.0%} of the day "
                       f"({src}) ≈ {total:,} tokens")

    def day_allowance(self, tokens_per_s: float | None = None) -> int:
        return self.plan(tokens_per_s)[0]

    def feature_allowance(self, tokens_per_s: float | None = None) -> int:
        if self.tokens_per_feature:
            return int(self.tokens_per_feature)
        return max(20_000, self.day_allowance(tokens_per_s) // 12)

    # --------------------------------------------------------------------- ledger
    def remaining(self, tokens_per_s: float | None = None) -> int:
        return max(0, self.day_allowance(tokens_per_s) - self.spent)

    @property
    def tight(self) -> bool:
        """Under a sixth of the day's allowance left: free oracles only, billed work needs a reason."""
        return self._left_fraction() < 0.17

    def _left_fraction(self) -> float:
        cap = self.day_allowance(None)
        return 1.0 if cap <= 0 else max(0.0, (cap - self.spent) / float(cap))

    def allow(self, estimate: int, *, feature: str = "", tokens_per_s: float | None = None) -> tuple[bool, str]:
        """May we spend `estimate` tokens? The refusal names the number, because "no" without a
        number sends the loop to retry the same call hoping for a different answer."""
        estimate = max(0, int(estimate))
        day = self.day_allowance(tokens_per_s)
        if self.spent + estimate > day:
            self.refused += 1
            return False, (f"{self.spent + estimate:,} tokens would exceed the day's ration of "
                           f"{day:,} ({self.basis or self.plan(tokens_per_s)[1]})")
        feat_cap = self.feature_allowance(tokens_per_s)
        if feature and self.by_feature.get(feature, 0) + estimate > feat_cap:
            self.refused += 1
            return False, (f"feature {feature} has spent {self.by_feature[feature]:,} of its "
                           f"{feat_cap:,} token allowance; escalate a free oracle instead of "
                           f"buying another session")
        return True, ""

    def spend(self, tokens: int, *, oracle: str = "", feature: str = "") -> int:
        tokens = max(0, int(tokens))
        self.spent += tokens
        if oracle:
            self.by_oracle[oracle] = self.by_oracle.get(oracle, 0) + tokens
        if feature:
            self.by_feature[feature] = self.by_feature.get(feature, 0) + tokens
        return self.spent

    def summary(self, tokens_per_s: float | None = None) -> str:
        day = self.day_allowance(tokens_per_s)
        return (f"tokens {self.spent:,}/{day:,} ({(1 - self._left_fraction()):.0%} of the day) · "
                f"{self.refused} refused · "
                + (", ".join(f"{k} {v:,}" for k, v in sorted(self.by_oracle.items(),
                                                             key=lambda kv: -kv[1])[:4]) or "nothing billed yet"))

    def to_dict(self) -> dict[str, Any]:
        return {"tokens_per_day": self.tokens_per_day, "tokens_per_feature": self.tokens_per_feature,
                "inference_share": self.inference_share, "spent": self.spent,
                "by_oracle": self.by_oracle, "by_feature": self.by_feature,
                "refused": self.refused, "basis": self.basis, "day_started": self.day_started}

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> "Ration":
        return Ration(int(raw.get("tokens_per_day") or 0), int(raw.get("tokens_per_feature") or 0),
                      float(raw.get("inference_share") or DEFAULT_INFERENCE_SHARE), DAY_S,
                      int(raw.get("spent") or 0), dict(raw.get("by_oracle") or {}),
                      dict(raw.get("by_feature") or {}), int(raw.get("refused") or 0),
                      str(raw.get("basis") or ""), float(raw.get("day_started") or 0))


class TokenBudget:
    """.gamebuilder/token_budget.json — the ration, its receipts, and the answer the broker asks for.

    Persistence is the point: a factory restarted at hour 14 must not behave as though the day's
    inference had not already been spent, and `gamebuilder status` must be able to say what the
    tokens bought. Writes are best-effort — an instrument that cannot be written is a debug line,
    never a reason to stop building.
    """

    FILE = "token_budget.json"

    def __init__(self, root: Path | str, *, calibration: Any = None,
                 clock: Callable[[], float] = time.time, **overrides: Any):
        self.root = Path(root)
        self.calibration = calibration
        self.clock = clock
        self.ration = Ration(**{k: v for k, v in overrides.items()
                                if k in Ration.__dataclass_fields__})
        self.load()
        self._stamp_day()

    @property
    def path(self) -> Path:
        return self.root / self.FILE

    def load(self) -> bool:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(raw, dict):
            return False
        self.ration = Ration.from_dict(raw)
        # A new day resets the spend, not the plan: yesterday's tokens are not today's excuse.
        if self.ration.day_started and (self.clock() - self.ration.day_started) > self.ration.day_s:
            log.info("token ration day rolled over (spent %s)", f"{self.ration.spent:,}")
            self.ration.spent, self.ration.by_feature, self.ration.by_oracle = 0, {}, {}
            self.ration.day_started = 0.0
        self._stamp_day()
        return True

    def _stamp_day(self) -> None:
        """Start the day from *this* object's clock, once."""
        if not self.ration.day_started:
            self.ration.day_started = self.clock()

    def save(self) -> Path | None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.ration.to_dict(), indent=1), encoding="utf-8")
            tmp.replace(self.path)
            return self.path
        except OSError as exc:                              # noqa: BLE001
            log.debug("token budget unwritable: %s", exc)
            return None

    # ------------------------------------------------------------- measured rate
    @property
    def tokens_per_s(self) -> float | None:
        if self.calibration is None:
            return None
        try:
            v = float(self.calibration.estimate("inference_tokens_per_s"))
        except Exception:                                   # noqa: BLE001
            return None
        return v if v > 0 else None

    def prime(self) -> str:
        """Record where the allowance came from, once, so the feed can say it out loud."""
        rate = self.tokens_per_s
        total, basis = self.ration.plan(rate)
        self.ration.basis = basis
        self.ration.day_started = self.ration.day_started or self.clock()
        self.save()
        return f"{total:,} tokens/day · {basis}"

    # --------------------------------------------------------------- the API used
    def allow(self, estimate: int, *, feature: str = "") -> tuple[bool, str]:
        ok, why = self.ration.allow(estimate, feature=feature, tokens_per_s=self.tokens_per_s)
        if not ok:
            log.info("token ration refused %s tokens: %s", f"{estimate:,}", why)
        return ok, why

    def spend(self, tokens: int, *, oracle: str = "", feature: str = "") -> int:
        spent = self.ration.spend(tokens, oracle=oracle, feature=feature)
        self.save()
        return spent

    @property
    def tight(self) -> bool:
        return self.ration.tight

    def remaining(self) -> int:
        return self.ration.remaining(self.tokens_per_s)

    def summary(self) -> str:
        return self.ration.summary(self.tokens_per_s)
