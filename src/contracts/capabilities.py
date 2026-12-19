from contracts.models import (
    MAX_BATCH,
    MAX_CONTEXT,
    MAX_ID,
    MAX_JOB_WAIT,
    MAX_TEXT,
    REGISTRY,
    Contract,
)


class SignalInfo(Contract):
    code: str
    title: str
    scale: str
    max_score: int
    evidence_from: int


class Capabilities(Contract):
    registry_version: str
    registry_digest: str
    signals: list[SignalInfo]
    limits: dict[str, int]


def describe_registry() -> Capabilities:
    return Capabilities(
        registry_version=REGISTRY.version,
        registry_digest=REGISTRY.digest,
        signals=[
            SignalInfo(
                code=item.code,
                title=item.title,
                scale=item.scale,
                max_score=item.max_score,
                evidence_from=item.evidence_from,
            )
            for item in REGISTRY.classes
        ],
        limits={
            "text": MAX_TEXT,
            "external_id": MAX_ID,
            "context": MAX_CONTEXT,
            "job_ids": MAX_BATCH,
            "job_wait_seconds": MAX_JOB_WAIT,
        },
    )
