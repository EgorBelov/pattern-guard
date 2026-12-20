from pydantic import ValidationError

from contracts.models import ContextMessage, ScoreFields, Signals, SignalsBase

from .usage import CallMetrics


class InvalidModelOutput(Exception):
    def __init__(self, reason: str = "bad_response_shape", metrics: CallMetrics = CallMetrics()) -> None:
        super().__init__(reason)
        self.reason = reason
        self.metrics = metrics


def completion_content(payload: object, *, gigachat: bool = False) -> str:
    try:
        choice = payload["choices"][0]
        if gigachat and isinstance(choice, dict):
            reason = choice.get("finish_reason")
            if reason in ("content_filter", "response_filter"):
                raise InvalidModelOutput(reason)
        content = choice["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise InvalidModelOutput("bad_response_shape") from None
    if choice.get("finish_reason") != "stop" or not isinstance(content, str):
        raise InvalidModelOutput("incomplete_completion")
    return content


def parse_signals(
    payload: object, message: ContextMessage, signal_model: type[SignalsBase] | type[ScoreFields] = Signals,
    *, gigachat: bool = False,
) -> SignalsBase | ScoreFields:
    content = completion_content(payload, gigachat=gigachat)
    try:
        return signal_model.model_validate_json(content, context={"message": message})
    except ValidationError as exc:
        first = exc.errors(include_url=False, include_context=False, include_input=False)[0]["type"]
        reason = {
            "json_invalid": "malformed_json", "quote_mismatch": "quote_mismatch",
        }.get(first, "schema_violation")
        raise InvalidModelOutput(reason) from None
