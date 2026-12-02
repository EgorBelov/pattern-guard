from typing import Annotated, ClassVar, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, create_model, model_validator

from registry import Registry, get_registry


def nonblank(value: str) -> str:
    if not value.strip() or "\0" in value:
        raise ValueError("expected nonempty text without NUL")
    value.encode("utf-8")
    return value


ExternalId = Annotated[str, Field(min_length=1, max_length=128), AfterValidator(nonblank)]
MessageText = Annotated[str, Field(min_length=1, max_length=4000), AfterValidator(nonblank)]
Binary = Annotated[int, Field(strict=True, ge=0, le=1)]
Severity = Annotated[int, Field(strict=True, ge=0, le=3)]
REGISTRY = get_registry()
SignalName = Literal[*REGISTRY.codes]
JobStatus = Literal["queued", "running", "completed", "needs_review", "failed"]
Target = Literal["product_or_situation", "idea_or_decision", "person", "group", "other", "unclear"]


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
    message_id: ExternalId = "message"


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
            if score >= item.evidence_from and item.code not in indicated:
                raise ValueError(f"missing evidence for {item.code}")
            if score == 0 and item.code in indicated:
                raise ValueError(f"unexpected evidence for {item.code}")
        return self

    def verify_quotes(self, message: ContextMessage) -> None:
        for entry in self.evidence:
            if entry.source_id != message.message_id or entry.quote not in message.text:
                raise ValueError("evidence must be an exact quote from the evaluated message")


def build_signals_model(registry: Registry) -> type[SignalsBase]:
    fields = {item.code: (Binary if item.scale == "binary" else Severity, ...) for item in registry.classes}
    signal_model = create_model("Signals", __base__=SignalsBase, **fields)
    signal_model._registry = registry
    return signal_model


Signals = build_signals_model(REGISTRY)


class Verdict(Contract):
    signals: Signals
    recommendation: Literal["allow", "review"]
    reason: Literal[
        "no_violation_signal", "moderation_signal", "missing_context",
        "stop_word", "context_unavailable",
    ]
    matched_signals: list[SignalName] = Field(default_factory=list, max_length=len(REGISTRY.classes))
    matched_stop_words: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=500,
    )
    profile_id: ExternalId
    profile_digest: Annotated[str, Field(min_length=8, max_length=64)]
    provider: Literal["mock", "deepseek", "groq"]
    model: str
    schema_version: str = "3"
    prompt_version: str = "2"
    registry_version: str | None = None
    registry_digest: str | None = None


class Accepted(Contract):
    job_id: UUID


class JobResult(Contract):
    job_id: UUID
    message_id: str
    version: int
    is_current: bool
    status: JobStatus
    attempts: int
    verdict: Verdict | None
    error: str | None
