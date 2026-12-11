import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator

from contracts.models import REGISTRY, ClassifyRequest, ContextMessage, Contract, ExternalId, MessageText


MAXIMUM = {item.code: item.max_score for item in REGISTRY.classes}


class Example(Contract):
    message_id: ExternalId
    text: MessageText
    context: list[ContextMessage] = Field(default_factory=list)
    context_expected: bool = Field(default=False, strict=True)
    labels: dict[str, int | None]
    prediction: dict[str, int | None] = Field(default_factory=dict)
    recommendation: Literal["allow", "review"] | None = None

    @field_validator("labels", "prediction", mode="before")
    @classmethod
    def validate_scores(cls, scores):
        if not isinstance(scores, dict):
            raise ValueError("Expected scores")
        for code, score in scores.items():
            if code not in MAXIMUM or (score is not None and
                                       (type(score) is not int or not 0 <= score <= MAXIMUM[code])):
                raise ValueError("Invalid signal or score")
        return scores

    def request(self, profile: str, without_context: bool) -> ClassifyRequest:
        return ClassifyRequest(
            message_id=self.message_id, text=self.text, profile_id=profile,
            context=[] if without_context else self.context, context_expected=self.context_expected,
        )


def workbook(path: Path):
    from scripts.icl_workbook import load_review

    rows, compared = load_review(path)
    for row in rows:
        if row.excluded:
            yield None
            continue
        saved = compared[row.id]
        prediction = {}
        for code in MAXIMUM:
            cell = saved.get(f"Система · {code}", "").strip()
            if cell:
                prediction[code] = int(cell)
        yield Example(message_id=row.id, text=row.text, labels=row.labels, prediction=prediction,
                      recommendation=saved.get("Рекомендация") or None)


def load_dataset(path: Path) -> tuple[list[Example], int]:
    examples = []
    ids = set()
    excluded = 0
    try:
        if path.suffix.lower() == ".xlsx":
            rows = workbook(path)
        else:
            rows = (Example.model_validate_json(line)
                    for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
        for row in rows:
            if row is None:
                excluded += 1
                continue
            if row.message_id in ids:
                raise ValueError("Duplicate ID")
            ids.add(row.message_id)
            row.request("default", False)  # Validate even the context omitted in an ablation.
            if not any(score is not None for score in row.labels.values()):
                excluded += 1
                continue
            examples.append(row)
    except ValueError:
        raise ValueError(f"Ошибка данных около записи {len(examples) + excluded + 1}. Проверьте ID, текст и оценки.") from None
    if not examples:
        raise ValueError("Нет примеров с ручной разметкой")
    return examples, excluded


def fingerprint(rows: list[Example]) -> str:
    data = [
        row.model_dump(exclude={"prediction", "recommendation"})
        for row in sorted(rows, key=lambda x: x.message_id)
    ]
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
