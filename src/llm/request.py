import json

from contracts.models import Signals, SignalsBase

from .config import LLMSettings


def completion_body(settings: LLMSettings, model: str, system: str, data: dict, format_spec: dict | None) -> dict:
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ],
    }
    if settings.provider == "gigachat":
        body.update(presence_penalty=0, provider={"sort": "price"})
    elif format_spec is not None:
        body["response_format"] = format_spec
    if settings.reasoning_effort is not None:
        body["reasoning_effort"] = settings.reasoning_effort
    elif settings.provider == "deepseek":
        body["thinking"] = {"type": "disabled"}
    elif model.startswith("openai/gpt-oss-"):
        body["reasoning_effort"] = "low"
    for option in ("temperature", "top_p", "max_tokens"):
        value = getattr(settings, option)
        if value is not None:
            body[option] = value
    return body


def response_format(settings: LLMSettings, signal_model: type[SignalsBase] = Signals) -> dict | None:
    if settings.provider == "gigachat":
        return None
    if settings.structured_output == "json_object":
        return {"type": "json_object"}
    # The contract already requires every property and forbids extras on both objects.
    return {
        "type": "json_schema",
        "json_schema": {"name": "signals", "strict": True, "schema": signal_model.model_json_schema()},
    }
