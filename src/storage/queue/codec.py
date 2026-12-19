import hashlib
import json

from contracts.models import (
    EXTENSION_SCORES,
    REGISTRY,
    LEGACY_SIGNAL_SCHEMA_VERSIONS,
    LEGACY_VERDICT_SCHEMA_VERSIONS,
    JobResult,
    MessageVersion,
    StoredSignals,
)

LEGACY_DEFAULT_PROFILE_DIGEST = "b7fb6518b83f"


def payload_hash(payload: dict) -> str:
    normalized = MessageVersion.model_validate(payload).model_dump(mode="json")
    if normalized["profile_ref"] is None:
        del normalized["profile_ref"]  # Preserve hashes written before migration 008.
    return hashlib.sha256(json.dumps(normalized, sort_keys=True).encode()).hexdigest()


def same_message_payload(stored: dict, incoming: dict) -> bool:
    # Compare through the current defaults so v1 payloads can be redelivered.
    return MessageVersion.model_validate(stored).model_dump(mode="json") == incoming


def decode_job_result(row: dict) -> JobResult:
    verdict = row.get("verdict")
    if verdict is not None:
        version = verdict.get("schema_version")
        signals = verdict.get("signals")
        missing = {
            code: None
            for code, old_versions in LEGACY_SIGNAL_SCHEMA_VERSIONS.items()
            if isinstance(signals, dict)
            and code in StoredSignals.model_fields
            and version in old_versions
            and code not in signals
        }
        if isinstance(signals, dict) and verdict.get("registry_digest") not in REGISTRY.compatible_digests:
            missing.update(dict.fromkeys(EXTENSION_SCORES.difference(signals)))
        if version in LEGACY_VERDICT_SCHEMA_VERSIONS or missing:
            verdict = dict(verdict)
            if version in LEGACY_VERDICT_SCHEMA_VERSIONS:
                verdict.setdefault("prompt_version", "2")
            if version == "1":
                # v1 always used the policy now represented by the built-in default.
                verdict.pop("policy_version", None)
                verdict.setdefault("profile_id", "default")
                verdict.setdefault("profile_digest", LEGACY_DEFAULT_PROFILE_DIGEST)
            if missing:
                verdict["signals"] = {**signals, **missing}
            row = {**row, "verdict": verdict}
    return JobResult.model_validate(row)
