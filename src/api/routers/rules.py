"""Private editor. The authenticated integration attests source and operator, never the end user."""
import asyncio
import hashlib
import hmac
import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import Field, StrictBool, ValidationError, model_validator

from api.dependencies import QueueStorage
from contracts.models import Contract, ExternalId, REGISTRY, SignalName, VerdictAction
from moderation.preview import estimate
from moderation.profile import (
    LevelZeroRules, LoadedProfile, Profile, StopWord, UnknownProfile, digest, effective_actions,
)
from storage.rules import create_version, read_private


async def signed_scope(request: Request, source_key: UUID, x_rules_signature: Annotated[str, Header()] = ''):
    state = request.app.state
    path = request.scope['route'].path.rsplit('/', 1)[-1]
    signed = f'v1/rules/{source_key}/{path}\n'.encode() + await request.body()
    expected = hmac.new(state.rules_key, signed, 'sha256').hexdigest()
    if not state.rules_key or not hmac.compare_digest(expected.encode(), x_rules_signature.encode()):
        raise HTTPException(403, 'rules_forbidden')
    return state.tenant_id, state.integration_id, source_key


Scope = Annotated[tuple, Depends(signed_scope)]
router = APIRouter(prefix='/rules/{source_key}')


class RuleBase(Contract):
    profile_id: ExternalId
    version_id: UUID | None = None


class RuleLocal(Contract):
    stop_enabled: StrictBool
    stop_words: list[StopWord] = Field(max_length=500)
    level_zero: LevelZeroRules | None


class RuleDraft(RuleBase):
    local: RuleLocal | None = None
    restore: RuleBase | None = None
    base_digest: ExternalId
    registry_digest: ExternalId
    levels: dict[SignalName, Annotated[int, Field(strict=True, ge=0, le=3)]] | None = Field(default=None, min_length=1)
    actions: dict[SignalName, list[VerdictAction]] | None = None

    @model_validator(mode="after")
    def require_rule(self):
        if self.levels is None and self.actions is None:
            raise ValueError("levels or actions required")
        return self


class RulePreview(Contract):
    draft: RuleDraft
    samples: list[dict] = Field(max_length=100)


class RuleCreate(RuleDraft):
    request_id: UUID
    author_ref: ExternalId


class RuleComparison(Contract):
    before: RuleBase
    after: RuleBase


class RuleHistory(Contract):
    before_number: int | None = Field(default=None, ge=1, le=2147483647, strict=True)


async def resolve(conn, scope, request, base):
    try:
        if base.version_id:
            return await read_private(conn, *scope, base.profile_id, base.version_id)
        return request.app.state.profiles.resolve(base.profile_id)
    except UnknownProfile:
        raise HTTPException(404, 'rule_not_found') from None


def levels(profile):
    result = {}
    for item in REGISTRY.classes:
        if profile.actions is not None:
            actions = profile.actions[item.code]
            if item.scale == 'binary':
                result[item.code] = 1 if actions[0] != 'skip' else 0
            else:
                result[item.code] = next((i + 1 for i, action in enumerate(actions) if action != 'skip'), 0)
            continue
        rule = getattr(profile.attention, item.code)
        result[item.code] = int(rule) if item.scale == 'binary' else (rule.from_level if rule.enabled else 0)
    return result


def changes(before, after):
    old, new = levels(before), levels(after)
    return {key: [old[key], value] for key, value in new.items() if old[key] != value}


def apply_levels(base, draft):
    if base.digest != draft.base_digest or draft.registry_digest != REGISTRY.digest:
        raise HTTPException(409, 'rule_base_changed')
    document = base.profile.model_dump(mode='json')
    attention = document['attention']
    for item in REGISTRY.classes:
        if item.code not in draft.levels:
            continue
        value = draft.levels[item.code]
        if value > item.max_score:
            raise HTTPException(422, 'invalid_threshold')
        if item.scale == 'binary':
            attention[item.code] = bool(value)
        else:
            attention[item.code]['enabled'] = bool(value)
            if value:
                attention[item.code]['from_level'] = value
    if draft.local is not None:
        attention['stop_words'] = draft.local.stop_enabled
        document['stop_words'] = draft.local.stop_words
        document['level_zero'] = draft.local.level_zero
    try:
        return Profile.model_validate(document)
    except ValidationError:
        raise HTTPException(422, 'invalid_local_rules') from None


def apply_actions(base, draft):
    if base.digest != draft.base_digest or draft.registry_digest != REGISTRY.digest:
        raise HTTPException(409, 'rule_base_changed')
    document = base.profile.model_dump(mode='json')
    merged = effective_actions(base.profile)
    for item in REGISTRY.classes:
        if item.code not in draft.actions:
            continue
        values = draft.actions[item.code]
        if len(values) != item.max_score:
            raise HTTPException(422, 'invalid_actions')
        merged[item.code] = list(values)
    document['actions'] = merged
    if draft.local is not None:
        document['attention']['stop_words'] = draft.local.stop_enabled
        document['stop_words'] = draft.local.stop_words
        document['level_zero'] = draft.local.level_zero
    try:
        return Profile.model_validate(document)
    except ValidationError:
        raise HTTPException(422, 'invalid_actions') from None


def local(profile):
    return dict(stop_enabled=profile.attention.stop_words, stop_words=profile.stop_words, level_zero=profile.level_zero)


async def proposed(conn, scope, request, base, draft):
    if not draft.restore:
        return apply_actions(base, draft) if draft.actions is not None else apply_levels(base, draft)
    if draft.local is not None or not draft.restore.version_id:
        raise HTTPException(422, 'invalid_restore')
    if base.digest != draft.base_digest or draft.registry_digest != REGISTRY.digest:
        raise HTTPException(409, 'rule_base_changed')
    # Copy the exact immutable document, including inactive thresholds and local rules.
    restored = await resolve(conn, scope, request, draft.restore)
    if draft.actions is not None:
        if effective_actions(restored.profile) != draft.actions:
            raise HTTPException(409, 'rule_restore_changed')
    elif draft.levels is None or levels(restored.profile) != draft.levels:
        raise HTTPException(409, 'rule_restore_changed')
    return restored.profile


@router.post('/read')
async def read(base: RuleBase, request: Request, scope: Scope, storage: QueueStorage) -> dict:
    async with storage.pool.connection() as conn:
        loaded = await resolve(conn, scope, request, base)
        request_id = None
        if base.version_id:
            row = await (await conn.execute('''
                SELECT request_id FROM pg_rule_versions
                WHERE tenant_id=%s AND integration_id=%s AND source_key=%s AND id=%s
            ''', (*scope, base.version_id))).fetchone()
            request_id = row['request_id']
        return dict(source_key=scope[2], request_id=request_id, profile_id=loaded.id,
                    version_id=base.version_id, digest=loaded.digest,
                    registry_digest=REGISTRY.digest, levels=levels(loaded.profile),
                    actions=effective_actions(loaded.profile), document=loaded.profile)


@router.post('/validate')
async def validate(draft: RuleDraft, request: Request, scope: Scope, storage: QueueStorage) -> dict:
    async with storage.pool.connection() as conn:
        base = await resolve(conn, scope, request, draft)
        result = await proposed(conn, scope, request, base, draft)
        return dict(source_key=scope[2], digest=digest(result), levels=levels(result),
                    actions=effective_actions(result), local=local(result), changes=changes(base.profile, result))


@router.post('/preview')
async def preview(data: RulePreview, request: Request, scope: Scope, storage: QueueStorage) -> dict:
    async with storage.pool.connection() as conn:
        base = await resolve(conn, scope, request, data.draft)
        result = await proposed(conn, scope, request, base, data.draft)
    candidate = LoadedProfile(base.id, digest(result), result)
    counts = await asyncio.to_thread(estimate, data.samples, base, candidate)
    return dict(source_key=scope[2], digest=candidate.digest, **counts)


@router.post('/versions')
async def create(draft: RuleCreate, request: Request, scope: Scope, storage: QueueStorage) -> dict:
    canonical = draft.model_dump(mode='json')
    for key in ('local', 'restore', 'actions', 'levels'):
        # Retain hashes of requests sent before actions existed, and make
        # request hashes independent of the unused rule representation.
        if canonical.get(key) is None:
            canonical.pop(key, None)
    fingerprint = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
    async with storage.pool.connection() as conn, conn.transaction():
        await conn.execute('SELECT pg_advisory_xact_lock(409921318, hashtext(%s))', (str(scope[2]),))
        row = await (await conn.execute('''
            SELECT id,request_hash,profile_digest FROM pg_rule_versions
            WHERE tenant_id=%s AND integration_id=%s AND source_key=%s AND request_id=%s
        ''', (*scope, draft.request_id))).fetchone()
        if row:
            if row['request_hash'] != fingerprint:
                raise HTTPException(409, 'rule_request_conflict')
            version_id, result_digest = row['id'], row['profile_digest']
        else:
            base = await resolve(conn, scope, request, draft)
            result = await proposed(conn, scope, request, base, draft)
            ref = await create_version(conn, *scope, draft.profile_id, result.model_dump(mode='json'),
                                       author_ref=draft.author_ref, previous_id=draft.version_id,
                                       request_id=draft.request_id, request_hash=fingerprint)
            version_id, result_digest = ref.version_id, digest(result)
        return dict(source_key=scope[2], profile_id=draft.profile_id, version_id=version_id,
                    request_id=draft.request_id, digest=result_digest)


@router.post('/history')
async def history(page: RuleHistory, scope: Scope, storage: QueueStorage) -> dict:
    async with storage.pool.connection() as conn:
        rows = await conn.execute('''
            SELECT id AS version_id,profile_id,version_no,previous_id,profile_digest,registry_digest,author_ref,created_at
            FROM pg_rule_versions WHERE tenant_id=%s AND integration_id=%s AND source_key=%s
              AND (%s::integer IS NULL OR version_no < %s) ORDER BY version_no DESC LIMIT 50
        ''', (*scope, page.before_number, page.before_number))
        return dict(source_key=scope[2], versions=await rows.fetchall())


@router.post('/compare')
async def compare(pair: RuleComparison, request: Request, scope: Scope, storage: QueueStorage) -> dict:
    async with storage.pool.connection() as conn:
        a = (await resolve(conn, scope, request, pair.before)).profile
        b = (await resolve(conn, scope, request, pair.after)).profile
        return dict(source_key=scope[2], changes=changes(a, b), local_changed=(
            a.stop_words != b.stop_words or a.level_zero != b.level_zero or a.attention.stop_words != b.attention.stop_words))
