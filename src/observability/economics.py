from contextvars import ContextVar
from collections import Counter
from dataclasses import dataclass, field

from contracts.models import Usage


current_calls: ContextVar[list | None] = ContextVar("current_calls", default=None)


@dataclass
class CallTotals:
    stages: Counter = field(default_factory=Counter)
    tokens: Counter = field(default_factory=Counter)
    cost: float = 0.0
    unpriced: int = 0

    def add(self, stage: str, usage: Usage | None, cost: float | None) -> None:
        self.stages[stage] += 1
        if usage is not None:
            self.tokens.update(usage.model_dump(exclude_none=True))
        if cost is None:
            self.unpriced += 1
        else:
            self.cost += cost

    def snapshot(self) -> dict:
        return {
            "calls": self.stages.total(), "stages": dict(self.stages), "known_tokens": dict(self.tokens),
            "unpriced_calls": self.unpriced, "known_cost_usd": self.cost,
            "estimated_cost_usd": None if self.unpriced else self.cost,
        }


class Economics:
    def __init__(self):
        self.classifications = 0
        self.total = CallTotals()
        self.stages: dict[str, CallTotals] = {}
        self.models: dict[tuple[str, str], CallTotals] = {}

    def record(self, provider: str, model: str, stage: str, usage: Usage | None, cost: float | None) -> None:
        if (calls := current_calls.get()) is not None:
            calls.append(dict(provider=provider, model=model, stage=stage, cost=cost,
                              **(usage.model_dump(exclude_none=True) if usage else {})))
        self.total.add(stage, usage, cost)
        self.stages.setdefault(stage, CallTotals()).add(stage, usage, cost)
        self.models.setdefault((provider, model), CallTotals()).add(stage, usage, cost)

    def snapshot(self) -> dict:
        result = self.total.snapshot()
        cost = result["estimated_cost_usd"]
        return {
            **result,
            "classifications": self.classifications,
            "cost_per_1000_usd": cost * 1000 / self.classifications if self.classifications and cost is not None else None,
            "by_stage": {key: totals.snapshot() for key, totals in self.stages.items()},
            "models": [
                {"provider": provider, "model": model, **totals.snapshot()}
                for (provider, model), totals in sorted(self.models.items())
            ],
        }
