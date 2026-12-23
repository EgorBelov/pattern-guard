import asyncio
from collections import Counter
from dataclasses import dataclass

import httpx

from contracts.models import REGISTRY
from llm.config import LLMSettings
from llm.gateway import Gateway, InvalidModelOutput, ProviderFailure, warn_provider_data
from moderation.classifier import classify_message
from moderation.profile import ProfileStore

from .dataset import MAXIMUM, Example, fingerprint
from .metrics import Scores, ratio


@dataclass
class Outcome:
    scores: dict[str, int | None]
    recommendation: str | None = None
    error: str | None = None
    needs_context: bool | None = None


def report(rows: list[Example], outcomes: list[Outcome], excluded: int, config: dict) -> dict:
    metrics = {code: Scores(maximum) for code, maximum in MAXIMUM.items()}
    for row, outcome in zip(rows, outcomes, strict=True):
        for code, metric in metrics.items():
            metric.add(row.labels.get(code), outcome.scores.get(code))
    decisions = Counter(o.recommendation for o in outcomes if o.recommendation)
    return {
        "dataset_sha256": fingerprint(rows), "registry_digest": REGISTRY.digest,
        "registry_version": REGISTRY.version, "config": config,
        "examples": len(rows), "excluded": excluded,
        "errors": dict(Counter(o.error for o in outcomes if o.error)),
        "decisions": dict(decisions), "review_rate": ratio(decisions["review"], decisions.total()),
        "needs_context_rate": ratio(sum(o.needs_context is True for o in outcomes),
                                    sum(o.needs_context is not None for o in outcomes)),
        "signals": {code: metric.report() for code, metric in metrics.items()},
    }


def score_saved(rows: list[Example], excluded: int) -> dict:
    results = [Outcome(row.prediction, row.recommendation) for row in rows]
    result = report(rows, results, excluded, {"source": "saved"})
    if not any(item["scored"] for item in result["signals"].values()):
        raise ValueError("Нет пар ручная оценка / прогноз")
    return result


async def run(
    rows: list[Example], excluded: int, settings: LLMSettings, *, profile: str = "default",
    without_context: bool = False, transport=None,
) -> dict:
    profiles = ProfileStore.from_env()
    loaded = profiles.resolve(profile)
    requests = [row.request(profile, without_context) for row in rows]
    outcomes = []
    refinement_versions = set()
    warn_provider_data(settings)
    async with httpx.AsyncClient(timeout=settings.timeout, trust_env=False, transport=transport) as client:
        gateway = Gateway(settings, client)
        for message in requests:
            await asyncio.sleep(gateway.limiter.cooldown_remaining())
            try:
                verdict = await classify_message(gateway, message, profiles, all_classes=True)
            except InvalidModelOutput:
                outcomes.append(Outcome({}, error="invalid_model_output"))
            except ProviderFailure as exc:
                outcomes.append(Outcome({}, error=exc.code))
                if exc.code in {"provider_http_401", "provider_http_403"}:
                    raise ValueError("Провайдер отклонил авторизацию") from None
            else:
                if getattr(verdict, "refinement", None):
                    refinement_versions.add(verdict.refinement.prompt_version)
                signals = verdict.signals
                scores = {code: getattr(signals, code) for code in MAXIMUM} if signals else {}
                outcomes.append(Outcome(scores, verdict.recommendation,
                                        needs_context=getattr(signals, "needs_context", None)))
    result = report(rows, outcomes, excluded, {
        "source": "run", "provider": settings.provider, "model": settings.model,
        "profile": profile, "profile_digest": loaded.digest, "prompt_version": gateway.prompts.version,
        "refinement_model": gateway.refinement_model if gateway.refinement_enabled else None,
        "refinement_prompt_versions": sorted(refinement_versions),
        "prices_per_million_usd": {
            "input": settings.price_input, "output": settings.price_output,
            "cached_input": settings.price_cached_input,
            "refinement_input": settings.refinement_price_input,
            "refinement_output": settings.refinement_price_output,
            "refinement_cached_input": settings.refinement_price_cached_input,
        },
        "temperature": settings.temperature, "top_p": settings.top_p, "max_tokens": settings.max_tokens,
        "reasoning_effort": settings.reasoning_effort, "structured_output": settings.structured_output,
        "without_context": without_context, "cache": "off",
    })
    result["stats"] = gateway.stats.snapshot()
    return result


def compare(first: dict, second: dict) -> dict:
    for key in ("dataset_sha256", "registry_digest"):
        if first[key] != second[key]:
            raise ValueError("Для сравнения нужны одинаковые данные, разметка и реестр")
    deltas = {}
    for code, baseline in first["signals"].items():
        candidate = second["signals"][code]
        complete = baseline["labelled"] == baseline["scored"] == candidate["scored"]
        changes = {}
        for key in ("coverage", "precision", "recall", "f1", "exact_accuracy", "mae", "quadratic_kappa"):
            a, b = baseline[key], candidate[key]
            changes[key] = b - a if None not in (a, b) and (complete or key == "coverage") else None
        deltas[code] = changes

    def summary(data):
        stats = data.get("stats", {})
        return {"config": data["config"], "review_rate": data["review_rate"], "errors": data["errors"],
                "cost_per_1000_usd": stats.get("economics", {}).get("cost_per_1000_usd"),
                "p95_call_ms": stats.get("latency_ms", {}).get("p95")}

    return {"baseline": summary(first), "candidate": summary(second), "delta": deltas}
