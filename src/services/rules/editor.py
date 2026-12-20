"""Private editor. The authenticated integration attests source and operator, never the end user."""

import asyncio
import hashlib
import json

from contracts.capabilities import describe_registry
from contracts.models import REGISTRY
from contracts.rules import (
    RuleBase,
    RuleComparison,
    RuleCreate,
    RuleDraft,
    RuleHistory,
    RulePreview,
)
from moderation.preview import estimate
from moderation.profile import (
    LoadedProfile,
    UnknownProfile,
    digest,
    effective_actions,
)
from services.errors import ServiceError
from storage.postgres import Storage
from storage.rules import (
    create_version,
    list_versions,
    lock_request,
    read_private,
    version_request_id,
)

from .draft import apply_draft, changes, check_base, levels, local


async def resolve(conn, scope, profiles, base):
    try:
        if base.version_id:
            return await read_private(conn, *scope, base.profile_id, base.version_id)
        return profiles.resolve(base.profile_id)
    except UnknownProfile:
        raise ServiceError(404, "rule_not_found") from None


async def proposed(conn, scope, profiles, base, draft):
    if not draft.restore:
        return apply_draft(base, draft)
    if draft.local is not None or not draft.restore.version_id:
        raise ServiceError(422, "invalid_restore")
    check_base(base, draft)
    # Copy the exact immutable document, including inactive thresholds and local rules.
    restored = await resolve(conn, scope, profiles, draft.restore)
    if draft.actions is not None:
        if effective_actions(restored.profile) != draft.actions:
            raise ServiceError(409, "rule_restore_changed")
    elif draft.levels is None or levels(restored.profile) != draft.levels:
        raise ServiceError(409, "rule_restore_changed")
    return restored.profile


async def read(base: RuleBase, profiles, scope: tuple, storage: Storage) -> dict:
    async with storage.pool.connection() as conn:
        loaded = await resolve(conn, scope, profiles, base)
        request_id = None
        if base.version_id:
            request_id = await version_request_id(conn, scope, base.version_id)
        return dict(
            source_key=scope[2],
            request_id=request_id,
            profile_id=loaded.id,
            version_id=base.version_id,
            digest=loaded.digest,
            registry_digest=REGISTRY.digest,
            signals=describe_registry().signals,
            projected_digest=digest(loaded.profile),
            levels=levels(loaded.profile),
            actions=effective_actions(loaded.profile),
            document=loaded.profile,
        )


async def validate(draft: RuleDraft, profiles, scope: tuple, storage: Storage) -> dict:
    async with storage.pool.connection() as conn:
        base = await resolve(conn, scope, profiles, draft)
        result = await proposed(conn, scope, profiles, base, draft)
        return dict(
            source_key=scope[2],
            digest=digest(result),
            levels=levels(result),
            actions=effective_actions(result),
            local=local(result),
            changes=changes(base.profile, result),
        )


async def preview(data: RulePreview, profiles, scope: tuple, storage: Storage) -> dict:
    async with storage.pool.connection() as conn:
        base = await resolve(conn, scope, profiles, data.draft)
        result = await proposed(conn, scope, profiles, base, data.draft)
    candidate = LoadedProfile(base.id, digest(result), result)
    counts = await asyncio.to_thread(estimate, data.samples, base, candidate)
    return dict(source_key=scope[2], digest=candidate.digest, **counts)


async def create(draft: RuleCreate, profiles, scope: tuple, storage: Storage) -> dict:
    fingerprint = request_hash(draft)

    async with storage.pool.connection() as conn, conn.transaction():
        row = await lock_request(conn, scope, draft.request_id)
        if row:
            if row["request_hash"] != fingerprint:
                raise ServiceError(409, "rule_request_conflict")
            version_id, result_digest = row["id"], row["profile_digest"]
        else:
            base = await resolve(conn, scope, profiles, draft)
            result = await proposed(conn, scope, profiles, base, draft)
            ref = await create_version(
                conn,
                *scope,
                draft.profile_id,
                result.model_dump(mode="json"),
                author_ref=draft.author_ref,
                previous_id=draft.version_id,
                request_id=draft.request_id,
                request_hash=fingerprint,
            )
            version_id, result_digest = ref.version_id, digest(result)
        return dict(
            source_key=scope[2],
            profile_id=draft.profile_id,
            version_id=version_id,
            request_id=draft.request_id,
            digest=result_digest,
        )


async def history(page: RuleHistory, scope: tuple, storage: Storage) -> dict:
    async with storage.pool.connection() as conn:
        rows = await list_versions(conn, scope, page.before_number)
        return dict(source_key=scope[2], versions=rows)


async def compare(pair: RuleComparison, profiles, scope: tuple, storage: Storage) -> dict:
    async with storage.pool.connection() as conn:
        a = (await resolve(conn, scope, profiles, pair.before)).profile
        b = (await resolve(conn, scope, profiles, pair.after)).profile
        return dict(
            source_key=scope[2],
            changes=changes(a, b),
            local_changed=(
                a.stop_words != b.stop_words
                or a.level_zero != b.level_zero
                or a.attention.stop_words != b.attention.stop_words
            ),
        )


def request_hash(draft: RuleCreate) -> str:
    canonical = draft.model_dump(mode="json")
    for key in ("local", "restore", "actions", "levels"):
        # Retain hashes of requests sent before actions existed, and make
        # request hashes independent of the unused rule representation.
        if canonical.get(key) is None:
            canonical.pop(key, None)
    return hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
