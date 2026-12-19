from fastapi import APIRouter, Request

from contracts.models import (
    ClassifyRequest,
    FilteredVerdict,
    LocalVerdict,
    ScoresVerdict,
    Verdict,
)
from services import classification

router = APIRouter()


@router.post("/classify")
async def classify(
    message: ClassifyRequest, request: Request
) -> Verdict | LocalVerdict | ScoresVerdict | FilteredVerdict:
    return await classification.classify(request.app.state, message)
