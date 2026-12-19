import json

from contracts.models import Signals, SignalsBase

from .config import LLMSettings


def completion_body(settings: LLMSettings, model: str, system: str, data: dict, format_spec: dict) -> dict:
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ],
        "response_format": format_spec,
    }
    if settings.provider == "gigachat":
        body.pop("response_format")  # Cloud.ru request uses the JSON instructions in the prompt.
        body.update(presence_penalty=0, provider={"sort": "price"})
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


def response_format(settings: LLMSettings, signal_model: type[SignalsBase] = Signals) -> dict:
    if settings.structured_output == "json_object":
        return {"type": "json_object"}
    # The contract already requires every property and forbids extras on both objects.
    return {
        "type": "json_schema",
        "json_schema": {"name": "signals", "strict": True, "schema": signal_model.model_json_schema()},
    }
