from collections import Counter, deque
from math import ceil
from statistics import mean

from contracts.models import Usage

from .economics import Economics


class Stats:
    def __init__(self) -> None:
        self.economics = Economics()
        self.lost_attempts = 0
        self.model_calls = 0
        self.level_zero_reviews = 0
        self.format_retries = 0
        self.refinement_calls = 0
        self.refinement_outcomes: Counter[str] = Counter()
        self.invalid_output: Counter[str] = Counter()
        self.provider_failures: Counter[str] = Counter()
        self.cache: Counter[str] = Counter(hits=0, misses=0)
        self.tokens: Counter[str] = Counter(dict.fromkeys(Usage.model_fields, 0))
        self.latencies: deque[int] = deque(maxlen=1000)

    def record_call(self, latency_ms: int, usage: Usage | None) -> None:
        self.model_calls += 1
        self.latencies.append(latency_ms)
        if usage is not None:
            self.tokens.update(usage.model_dump(exclude_none=True))

    def snapshot(self) -> dict[str, object]:
        latencies = sorted(self.latencies)
        count = len(latencies)
        return {
            "economics": self.economics.snapshot(),
            "model_calls": self.model_calls,
            "lost_attempts": self.lost_attempts,
            "level_zero_reviews": self.level_zero_reviews,
            "format_retries": self.format_retries,
            "refinement_calls": self.refinement_calls,
            "refinement_outcomes": dict(self.refinement_outcomes),
            "invalid_output": dict(self.invalid_output),
            "provider_failures": dict(self.provider_failures),
            "cache": dict(self.cache),
            "tokens": dict(self.tokens),
            "latency_ms": {
                "count": count,
                "mean": mean(latencies) if count else None,
                "p50": latencies[ceil(count * 0.50) - 1] if count else None,
                "p95": latencies[ceil(count * 0.95) - 1] if count else None,
            },
        }
