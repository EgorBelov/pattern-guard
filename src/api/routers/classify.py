from fastapi import APIRouter, Request

from contracts.models import (
    ClassifyRequest,
    DirectResult,
)
from services import classification

router = APIRouter()


@router.post("/classify")
async def classify(
    message: ClassifyRequest, request: Request
) -> DirectResult:
    return await classification.classify(request.app.state, message)
