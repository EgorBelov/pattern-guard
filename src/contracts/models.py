from datetime import datetime
from typing import Annotated, ClassVar, Literal
from uuid import UUID, uuid4

from pydantic import (
    AfterValidator, BaseModel, ConfigDict, Field, ValidationInfo, create_model, field_validator, model_validator,
)
from pydantic_core import PydanticCustomError

from llm.prompts import PROMPT_VERSION
from registry import Registry, get_registry, registry_history

from .quotes import QuoteMismatch, restore_quote


def nonblank(value: str) -> str:
    if not value.strip() or "\0" in value:
        raise ValueError("expected nonempty text without NUL")
    value.encode("utf-8")
    return value


MAX_ID = 128
MAX_TEXT = 4096
MAX_CONTEXT = 8

ExternalId = Annotated[str, Field(min_length=1, max_length=MAX_ID), AfterValidator(nonblank)]
MessageText = Annotated[str, Field(min_length=1, max_length=MAX_TEXT), AfterValidator(nonblank)]
REGISTRY = get_registry()
VERDICT_SCHEMA_VERSION = "7"
LOCAL_VERDICT_SCHEMA_VERSION = "5"
CASCADE_VERDICT_SCHEMA_VERSION = "8"
LEGACY_VERDICT_SCHEMA_VERSIONS = {"1", "2", "3"}
LEGACY_SIGNAL_SCHEMA_VERSIONS = {
    "politics": LEGACY_VERDICT_SCHEMA_VERSIONS,
    "identity_attack": LEGACY_VERDICT_SCHEMA_VERSIONS | {"4", "6"},
}
# Schemas 7–9 shipped with these six scores. Extensions may be absent
# from historical JSONB, but the live provider contract stays strict.
BASE_SCORES = frozenset({"profanity", "negative_intensity", "spam", "harassment", "politics", "identity_attack"})
EXTENSION_SCORES = set(REGISTRY.codes) - BASE_SCORES
SignalName = Literal[*REGISTRY.codes]
VerdictAction = Literal["skip", "review", "delete"]
JobStatus = Literal["queued", "running", "completed", "needs_review", "failed"]
Target = Literal["product_or_situation", "idea_or_decision", "person", "group", "other", "unclear"]
VerdictReason = Literal[
    "no_violation_signal", "moderation_signal", "missing_context", "stop_word", "context_unavailable",
    "uncertain_signals", "possible_prompt_injection", "unresolved_refinement",
]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ContextMessage(Contract):
    message_id: ExternalId
    text: MessageText


class ProfileRef(Contract):
    source_key: UUID
    version_id: UUID


class MessageWithContext(ContextMessage):
    context: list[ContextMessage] = Field(default_factory=list, max_length=MAX_CONTEXT)
    profile_id: ExternalId = "default"
    profile_ref: ProfileRef | None = None
    single_pass: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    context_expected: Annotated[bool, Field(strict=True)] = True

    @model_validator(mode="after")
    def unique_source_ids(self):
        ids = {message.message_id for message in self.context}
        if self.message_id in ids or len(ids) != len(self.context):
            raise ValueError("message and context source IDs must be distinct")
        return self


class ClassifyRequest(MessageWithContext):
    message_id: ExternalId = Field(default_factory=lambda: f"msg-{uuid4().hex[:12]}")


class MessageVersion(MessageWithContext):
    version: Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]
    author_ref: ExternalId | None = None
    queue: Literal["live", "audit"] = "live"


class MessageEvent(MessageVersion):
    event_id: ExternalId


class Evidence(Contract):
    signal: SignalName
    source_id: ExternalId
    quote: Annotated[str, Field(min_length=1, max_length=300), AfterValidator(nonblank)]


    @field_validator("quote", mode="before")
    @classmethod
    def restore_model_quote(cls, quote: object, info: ValidationInfo) -> object:
        message = (info.context or {}).get("message")
        source_id = info.data.get("source_id")
        if message is None or source_id is None or not isinstance(quote, str):
            return quote
        try:
            return restore_quote(quote, message.text, same_source=source_id == message.message_id)
        except QuoteMismatch as exc:
            raise PydanticCustomError("quote_mismatch", str(exc)) from None


class SignalsBase(Contract):
    _registry: ClassVar[Registry]
    target: Target | None
    evidence: list[Evidence] = Field(max_length=max(8, len(REGISTRY.classes)))
    needs_context: Annotated[bool, Field(strict=True)]

    @model_validator(mode="after")
    def require_evidence(self):
        target_class = next((item.code for item in self._registry.classes if item.has_target), None)
        has_target = bool(target_class and getattr(self, target_class))
        if has_target != (self.target is not None):
            raise ValueError("target is required exactly when the target class score is nonzero")
        indicated = {entry.signal for entry in self.evidence}
        if indicated.difference(self._registry.codes):
            raise ValueError("evidence refers to a class outside this request")
        for item in self._registry.classes:
            score = getattr(self, item.code)
            if score is not None and score >= item.evidence_from and item.code not in indicated:
                raise ValueError(f"missing evidence for {item.code}")
            if not score and item.code in indicated:
                raise ValueError(f"unexpected evidence for {item.code}")
        return self

    def verify_quotes(self, message: ContextMessage) -> None:
        for entry in self.evidence:
            entry.quote = restore_quote(
                entry.quote, message.text, same_source=entry.source_id == message.message_id,
            )


class RoutingSignalsBase(SignalsBase):
    @model_validator(mode="after")
    def validate_uncertainty(self):
        if len(set(self.uncertain_signals)) != len(self.uncertain_signals):
            raise ValueError("duplicate uncertain class")
        if self.needs_context and not self.uncertain_signals:
            raise ValueError("needs_context requires at least one uncertain class")
        return self


def build_signals_model(
    registry: Registry, *, for_storage: bool = False, track_uncertainty: bool = False,
) -> type[SignalsBase]:
    fields = {}
    for item in registry.classes:
        score = Annotated[int, Field(strict=True, ge=0, le=item.max_score)]
        # Only stored verdicts from before the class was introduced may report it as unevaluated.
        fields[item.code] = (score | None if for_storage and (item.code in LEGACY_SIGNAL_SCHEMA_VERSIONS or item.code not in BASE_SCORES) else score, ...)
    if not any(item.has_target for item in registry.classes):
        fields["target"] = (type(None), ...)
    classes = Literal[*registry.codes]
    if registry.codes != REGISTRY.codes:
        selected_evidence = create_model("RefinementEvidence", __base__=Evidence, signal=(classes, ...))
        fields["evidence"] = (list[selected_evidence], Field(max_length=max(8, len(registry.classes))))
    if track_uncertainty:
        fields["uncertain_signals"] = (list[classes], Field(max_length=len(registry.codes)))
        signal_model = create_model("RoutingSignals", __base__=RoutingSignalsBase, **fields)
    else:
        name = "StoredSignals" if for_storage else "Signals"
        signal_model = create_model(name, __base__=SignalsBase, **fields)
    signal_model._registry = registry
    return signal_model


class ScoreFields(Contract):
    """Common marker for strict score-only responses of different registries."""


def build_scores_model(registry: Registry):
    return create_model(
        "ScoresOnly", __base__=ScoreFields,
        **{item.code: (Annotated[int, Field(strict=True, ge=0, le=item.max_score)], ...)
           for item in registry.classes},
    )


ScoresOnly = build_scores_model(REGISTRY)
Signals = build_signals_model(REGISTRY)
StoredSignals = build_signals_model(REGISTRY, for_storage=True)
RoutingSignals = build_signals_model(REGISTRY, track_uncertainty=True)


TokenCount = Annotated[int, Field(strict=True, ge=0)]


class Usage(Contract):
    prompt_tokens: TokenCount | None = None
    completion_tokens: TokenCount | None = None
    total_tokens: TokenCount | None = None
    cached_prompt_tokens: TokenCount | None = None


class VerdictMetadata(Contract):
    profile_id: ExternalId
    profile_digest: Annotated[str, Field(min_length=8, max_length=64)]
    registry_version: str | None = None
    registry_digest: str | None = None


class Refinement(Contract):
    status: Literal["resolved", "unresolved", "failed"]
    classes: list[SignalName] = Field(min_length=1, max_length=len(REGISTRY.classes))
    model: str
    prompt_version: str
    model_calls: Annotated[int, Field(ge=0)]
    usage: Usage | None = None
    latency_ms: int | None = None


class VerdictBase(VerdictMetadata):
    recommendation: Literal["allow", "review"]
    action: VerdictAction | None = Field(default=None, exclude_if=lambda value: value is None)
    reason: VerdictReason
    matched_signals: list[SignalName] = Field(default_factory=list, max_length=len(REGISTRY.classes))
    matched_stop_words: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=500,
    )
    provider: Literal["mock", "deepseek", "groq", "gigachat"]
    model: str
    schema_version: str = VERDICT_SCHEMA_VERSION
    prompt_version: str = PROMPT_VERSION
    usage: Usage | None = None
    latency_ms: int | None = None
    model_calls: int | None = None
    uncertain_signals: list[SignalName] | None = Field(default=None, exclude_if=lambda value: value is None)
    estimated_cost_usd: float | None = None
    cache_hit: bool | None = None
    confidence: Literal["certain", "uncertain"] | None = Field(default=None, exclude_if=lambda value: value is None)
    refinement: Refinement | None = None


class Verdict(VerdictBase):
    signals: Signals


class ScoresVerdict(VerdictBase):
    schema_version: Literal["9"]
    provider: Literal["gigachat"] = "gigachat"
    signals: ScoresOnly
    fallback: Literal["response_filter"] = "response_filter"


# Only the public result can contain nulls. The provider and cache use strict subset models.
_nullable_scores = {code: (ScoresOnly.model_fields[code].rebuild_annotation() | None, ...) for code in REGISTRY.codes}
PartialSignals = create_model("PartialSignals", __base__=Signals, **_nullable_scores)
PartialScores = create_model("PartialScores", __base__=ScoresOnly, **_nullable_scores)


class PartialVerdict(Verdict):
    schema_version: Literal["11", "12"]
    signals: PartialSignals


class PartialScoresVerdict(ScoresVerdict):
    schema_version: Literal["13"]
    signals: PartialScores


class FilteredVerdict(VerdictBase):
    schema_version: Literal["10"] = "10"
    provider: Literal["gigachat"] = "gigachat"
    recommendation: Literal["review"] = "review"
    reason: Literal["content_filter", "response_filter"]
    signals: None = None


def require_extension_scores(verdict):
    if verdict.registry_digest in REGISTRY.compatible_digests:
        for code in EXTENSION_SCORES:
            if getattr(verdict.signals, code) is None:
                raise ValueError(f"{code} score is required for the active registry")
    return verdict


if EXTENSION_SCORES:
    StoredScores = create_model(
        "StoredScores", __base__=ScoresOnly,
        **{code: (ScoresOnly.model_fields[code].rebuild_annotation() | None, ...) for code in EXTENSION_SCORES},
    )

    class StoredScoresVerdict(ScoresVerdict):
        signals: StoredScores

        @model_validator(mode="after")
        def require_current_scores(self):
            return require_extension_scores(self)
else:
    StoredScoresVerdict = ScoresVerdict


class StoredVerdict(VerdictBase):
    signals: StoredSignals

    @model_validator(mode="after")
    def require_current_scores(self):
        for code, legacy_versions in LEGACY_SIGNAL_SCHEMA_VERSIONS.items():
            if (code in self.signals._registry.codes and self.schema_version not in legacy_versions
                    and getattr(self.signals, code, 0) is None):
                raise ValueError(f"{code} score is required for new verdicts")
        return require_extension_scores(self)


class LocalRuleMatch(Contract):
    kind: Literal["stop_word", "blocked_domain", "known_spam_template"]
    value: Annotated[str, Field(min_length=1, max_length=253)]


class LocalVerdict(VerdictMetadata):
    signals: None = None
    recommendation: Literal["review"] = "review"
    action: VerdictAction | None = Field(default=None, exclude_if=lambda value: value is None)
    reason: Literal["local_rule"] = "local_rule"
    schema_version: Literal[LOCAL_VERDICT_SCHEMA_VERSION] = LOCAL_VERDICT_SCHEMA_VERSION
    model_calls: Literal[0] = 0
    matched_rules: list[LocalRuleMatch] = Field(min_length=1, max_length=1500)


class Accepted(Contract):
    job_id: UUID


def archived_contracts(registry: Registry):
    # Missing classes are explicitly unevaluated. Never accept their scores under an old digest.
    absent = {code: (type(None), None) for code in REGISTRY.codes if code not in registry.codes}
    tag = registry.digest
    fields = dict(registry_digest=(Literal[tag], ...))
    stored = create_model(f"StoredSignals_{tag}", __base__=build_signals_model(registry, for_storage=True), **absent)
    scores = create_model(f"ScoresOnly_{tag}", __base__=build_scores_model(registry), **absent)
    return (
        create_model(f"Verdict_{tag}", __base__=StoredVerdict, signals=(stored, ...), **fields),
        create_model(f"ScoresVerdict_{tag}", __base__=ScoresVerdict, signals=(scores, ...), **fields),
    )


# A wording-only registry update keeps the exact same wire contract.
ARCHIVED = {key: archived_contracts(reg) for key, reg in registry_history().items()
            if key == reg.digest and reg.codes != REGISTRY.codes}
DirectResult = PartialVerdict | PartialScoresVerdict | Verdict | LocalVerdict | ScoresVerdict | FilteredVerdict
for full, short in ARCHIVED.values():
    DirectResult |= full | short


class JobResult(Contract):
    job_id: UUID
    message_id: str
    version: int
    is_current: bool
    status: JobStatus
    attempts: int
    verdict: PartialVerdict | PartialScoresVerdict | StoredVerdict | StoredScoresVerdict | LocalVerdict | None
    error: str | None
    created_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    updated_at: datetime | None = None


class QueueCounts(Contract):
    queued: int = 0
    running: int = 0
    oldest_queued_seconds: float | None = None
    last_completed_at: datetime | None = None
    completed_1h: int = 0
    failed_1h: int = 0
    needs_review_1h: int = 0


class WorkerCounts(Contract):
    active: int
    paused: int


class QueueStats(Contract):
    live: QueueCounts
    audit: QueueCounts
    workers: WorkerCounts


MAX_BATCH = 100
MAX_JOB_WAIT = 5


class JobBatch(Contract):
    job_ids: list[UUID] = Field(min_length=1, max_length=MAX_BATCH)


class MissingJob(Contract):
    job_id: UUID
    error: Literal["not_found"] = "not_found"


class Feedback(Contract):
    feedback_id: ExternalId
    job_id: UUID
    version: int = Field(strict=True, ge=1, le=2_147_483_647)
    decision: Literal["delete", "keep", "acknowledge", "review", "allow", "unsure"]
    action_status: Literal["succeeded", "failed", "unknown", "not_required"]
    reason: SignalName | Literal["other"] | None = None
    source: Literal["moderator", "control"] = "moderator"

    @model_validator(mode="after")
    def consistent(self):
        if (self.decision == "delete") == (self.action_status == "not_required"):
            raise ValueError("Invalid action outcome")
        if (self.source == "control") != (self.decision in {"review", "allow", "unsure"}):
            raise ValueError("Invalid feedback source")
        return self
