"""Private editor. The authenticated integration attests source and operator, never the end user."""

from fastapi import APIRouter, Request

from api.dependencies import QueueStorage
from api.signatures import Scope
from contracts.rules import (
    RuleBase,
    RuleComparison,
    RuleCreate,
    RuleDraft,
    RuleHistory,
    RulePreview,
)
from services.rules import editor

router = APIRouter(prefix="/rules/{source_key}")


@router.post("/read")
async def read(base: RuleBase, request: Request, scope: Scope, storage: QueueStorage) -> dict:
    return await editor.read(base, request.app.state.profiles, scope, storage)


@router.post("/validate")
async def validate(draft: RuleDraft, request: Request, scope: Scope, storage: QueueStorage) -> dict:
    return await editor.validate(draft, request.app.state.profiles, scope, storage)


@router.post("/preview")
async def preview(data: RulePreview, request: Request, scope: Scope, storage: QueueStorage) -> dict:
    return await editor.preview(data, request.app.state.profiles, scope, storage)


@router.post("/versions")
async def create(draft: RuleCreate, request: Request, scope: Scope, storage: QueueStorage) -> dict:
    return await editor.create(draft, request.app.state.profiles, scope, storage)


@router.post("/history")
async def history(page: RuleHistory, scope: Scope, storage: QueueStorage) -> dict:
    return await editor.history(page, scope, storage)


@router.post("/compare")
async def compare(pair: RuleComparison, request: Request, scope: Scope, storage: QueueStorage) -> dict:
    return await editor.compare(pair, request.app.state.profiles, scope, storage)
