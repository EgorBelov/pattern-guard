from contracts.models import MessageWithContext, Refinement, Signals, SignalsBase
from llm.gateway import Gateway, InvalidModelOutput, ProviderFailure
from llm.prompts import GUARDED_REFINEMENT_PROMPT_VERSION, REFINEMENT_PROMPT_VERSION
from llm.usage import CallMetrics
from registry import Registry


def refinement_classes(
    gateway: Gateway, message: MessageWithContext, first: SignalsBase, *, possible_prompt_injection: bool,
) -> tuple[str, ...]:
    if not gateway.refinement_enabled or possible_prompt_injection:
        return ()
    if first.needs_context and not message.context:
        # A second model cannot retrieve a missing parent. Keep context_expected semantics.
        return ()
    uncertain = set(first.uncertain_signals)
    return tuple(code for code in gateway.registry.codes if code in uncertain)


def merge_refined_signals(
    first: Signals, refined: SignalsBase, classes: tuple[str, ...], registry: Registry,
) -> Signals:
    selected = set(classes)
    target_changed = any(item.has_target and item.code in selected for item in registry.classes)
    evidence = [entry for entry in first.evidence if entry.signal not in selected] + refined.evidence
    limit = max(8, len(registry.classes))
    if len(evidence) > limit:
        # Keep at least one quote per evidenced class before retaining any additional quotes.
        first_quote = {}
        for index, entry in enumerate(evidence):
            first_quote.setdefault(entry.signal, index)
        kept = set(first_quote.values())
        kept.update([i for i in range(len(evidence)) if i not in kept][:limit - len(kept)])
        evidence = [entry for i, entry in enumerate(evidence) if i in kept]
    return type(first).model_validate({
        **first.model_dump(),
        **{code: getattr(refined, code) for code in classes},
        "target": refined.target if target_changed else first.target,
        "needs_context": refined.needs_context,
        "evidence": [entry.model_dump() for entry in evidence],
    })


async def refine_signals(
    gateway: Gateway, message: MessageWithContext, first: Signals, classes: tuple[str, ...],
) -> tuple[Signals, Refinement, CallMetrics]:
    settings = gateway.settings
    version = GUARDED_REFINEMENT_PROMPT_VERSION if settings.prompt_injection_guard else REFINEMENT_PROMPT_VERSION
    try:
        result = await gateway.refine(message, classes)
    except (InvalidModelOutput, ProviderFailure) as exc:
        status = "failed"
        metrics = exc.metrics
        signals = first
    else:
        metrics = CallMetrics(result.usage, result.latency_ms, result.calls, result.cost)
        if result.signals.uncertain_signals:
            status = "unresolved"
            signals = first
        else:
            status = "resolved"
            signals = merge_refined_signals(first, result.signals, classes, gateway.registry)
    called = metrics.calls
    gateway.stats.refinement_calls += called
    gateway.stats.refinement_outcomes[status] += 1
    return signals, Refinement(
        status=status, classes=list(classes), model=gateway.refinement_model, prompt_version=version,
        model_calls=called, usage=metrics.usage, latency_ms=metrics.latency_ms,
    ), metrics
