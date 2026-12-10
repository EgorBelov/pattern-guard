from typing import Annotated, ClassVar, Literal
from uuid import UUID, uuid4

from pydantic import (
    AfterValidator, BaseModel, ConfigDict, Field, ValidationInfo, create_model, field_validator, model_validator,
)
from pydantic_core import PydanticCustomError

from registry import Registry, get_registry

from .quotes import QuoteMismatch, restore_quote


def nonblank(value: str) -> str:
    if not value.strip() or "\0" in value:
        raise ValueError("expected nonempty text without NUL")
    value.encode("utf-8")
    return value


ExternalId = Annotated[str, Field(min_length=1, max_length=128), AfterValidator(nonblank)]
MessageText = Annotated[str, Field(min_length=1, max_length=4000), AfterValidator(nonblank)]
REGISTRY = get_registry()
VERDICT_SCHEMA_VERSION = "4"
LEGACY_VERDICT_SCHEMA_VERSIONS = {"1", "2", "3"}
SignalName = Literal[*REGISTRY.codes]
JobStatus = Literal["queued", "running", "completed", "needs_review", "failed"]
Target = Literal["product_or_situation", "idea_or_decision", "person", "group", "other", "unclear"]
VerdictReason = Literal[
    "no_violation_signal", "moderation_signal", "missing_context", "stop_word", "context_unavailable",
    "possible_prompt_injection",
]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ContextMessage(Contract):
    message_id: ExternalId
    text: MessageText


class MessageWithContext(ContextMessage):
    context: list[ContextMessage] = Field(default_factory=list, max_length=8)
    profile_id: ExternalId = "default"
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


def build_signals_model(registry: Registry, *, for_storage: bool = False) -> type[SignalsBase]:
    fields = {}
    for item in registry.classes:
        score = Annotated[int, Field(strict=True, ge=0, le=item.max_score)]
        # Only stored verdicts from before the class was introduced may report it as unevaluated.
        fields[item.code] = (score | None if for_storage and item.code == "politics" else score, ...)
    name = "StoredSignals" if for_storage else "Signals"
    signal_model = create_model(name, __base__=SignalsBase, **fields)
    signal_model._registry = registry
    return signal_model


Signals = build_signals_model(REGISTRY)
StoredSignals = build_signals_model(REGISTRY, for_storage=True)


TokenCount = Annotated[int, Field(strict=True, ge=0)]


class Usage(Contract):
    prompt_tokens: TokenCount | None = None
    completion_tokens: TokenCount | None = None
    total_tokens: TokenCount | None = None
    cached_prompt_tokens: TokenCount | None = None


class VerdictBase(Contract):
    recommendation: Literal["allow", "review"]
    reason: VerdictReason
    matched_signals: list[SignalName] = Field(default_factory=list, max_length=len(REGISTRY.classes))
    matched_stop_words: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=500,
    )
    profile_id: ExternalId
    profile_digest: Annotated[str, Field(min_length=8, max_length=64)]
    provider: Literal["mock", "deepseek", "groq"]
    model: str
    schema_version: str = VERDICT_SCHEMA_VERSION
    prompt_version: str = "4"
    registry_version: str | None = None
    registry_digest: str | None = None
    usage: Usage | None = None
    latency_ms: int | None = None
    model_calls: int | None = None
    estimated_cost_usd: float | None = None
    cache_hit: bool | None = None


class Verdict(VerdictBase):
    signals: Signals


class StoredVerdict(VerdictBase):
    signals: StoredSignals

    @model_validator(mode="after")
    def require_current_politics_score(self):
        if self.schema_version not in LEGACY_VERDICT_SCHEMA_VERSIONS and getattr(self.signals, "politics", 0) is None:
            raise ValueError("politics score is required for new verdicts")
        return self


class Accepted(Contract):
    job_id: UUID


class JobResult(Contract):
    job_id: UUID
    message_id: str
    version: int
    is_current: bool
    status: JobStatus
    attempts: int
    verdict: StoredVerdict | None
    error: str | None
