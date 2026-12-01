import os
from dataclasses import dataclass
from typing import Literal


Provider = Literal["mock", "deepseek", "groq"]
PROVIDER_DEFAULTS = {
    "mock": ("", "mock-v1"),
    "deepseek": ("https://api.deepseek.com", "deepseek-flash"),
    "groq": ("https://api.groq.com/openai/v1", "openai/gpt-oss-20b"),
}
DEEPSEEK_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
GROQ_EFFORTS = DEEPSEEK_EFFORTS | {"default"}
GROQ_GPT_OSS_EFFORTS = {"low", "medium", "high"}


def optional_sampling_value(name: str, maximum: float) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    if not 0 <= value <= maximum:
        raise ValueError(f"{name} must be between 0 and {maximum}")
    return value


@dataclass(frozen=True)
class LLMSettings:
    provider: Provider
    base_url: str
    model: str
    key: str
    timeout: int
    reasoning_effort: str | None = None
    temperature: float | None = None
    top_p: float | None = None

    @classmethod
    def from_env(cls):
        provider = os.environ.get("LLM_PROVIDER", "mock").strip().lower()
        if provider not in PROVIDER_DEFAULTS:
            raise ValueError("LLM_PROVIDER must be mock, deepseek or groq")
        base_url, default_model = PROVIDER_DEFAULTS[provider]
        key = os.environ.get("LLM_API_KEY", "").strip()
        if provider != "mock" and not key:
            raise ValueError("LLM_API_KEY is required for the selected provider")
        timeout = int(os.environ.get("LLM_TIMEOUT_SECONDS", "30"))
        if not 1 <= timeout <= 120:
            raise ValueError("LLM_TIMEOUT_SECONDS must be between 1 and 120")
        model = os.environ.get("LLM_MODEL", "").strip() or default_model
        reasoning_effort = os.environ.get("LLM_REASONING_EFFORT", "").strip().lower() or None
        allowed_efforts = DEEPSEEK_EFFORTS if provider == "deepseek" else GROQ_EFFORTS
        if provider == "groq" and model in {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}:
            allowed_efforts = GROQ_GPT_OSS_EFFORTS
        if reasoning_effort is not None and reasoning_effort not in allowed_efforts:
            choices = ", ".join(sorted(allowed_efforts))
            raise ValueError(f"LLM_REASONING_EFFORT for {model} must be one of {choices}")

        temperature = optional_sampling_value("LLM_TEMPERATURE", 2)
        top_p = optional_sampling_value("LLM_TOP_P", 1)
        if provider == "deepseek" and top_p == 0:
            raise ValueError("LLM_TOP_P must be greater than 0 for DeepSeek")
        return cls(
            provider, base_url, model, key, timeout,
            reasoning_effort=reasoning_effort, temperature=temperature, top_p=top_p,
        )
