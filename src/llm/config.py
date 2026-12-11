import os
from dataclasses import dataclass
from math import isfinite
from typing import Literal

from settings import env_int, worker_concurrency


StructuredOutput = Literal["json_object", "json_schema"]
Provider = Literal["mock", "deepseek", "groq", "gigachat"]
PROVIDER_DEFAULTS = {
    "gigachat": ("https://foundation-models.api.cloud.ru/v1", "GigaChat/GigaChat-4-708B-A41"),
    "mock": ("", "mock-v1"),
    "deepseek": ("https://api.deepseek.com", "deepseek-flash"),
    "groq": ("https://api.groq.com/openai/v1", "openai/gpt-oss-20b"),
}
DEEPSEEK_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
GROQ_EFFORTS = DEEPSEEK_EFFORTS | {"default"}
GROQ_GPT_OSS_EFFORTS = {"low", "medium", "high"}
GROQ_STRICT_MODELS = {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}


def env_switch(name: str) -> bool:
    value = os.environ.get(name, "").strip().lower() or "off"
    if value not in ("on", "off"):
        raise ValueError(f"{name} must be on or off")
    return value == "on"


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


def optional_price(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a nonnegative finite number") from exc
    if not isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a nonnegative finite number")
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
    price_input: float | None = None
    price_output: float | None = None
    price_cached_input: float | None = None
    structured_output: StructuredOutput = "json_object"
    max_tokens: int | None = None
    max_concurrency: int = 4
    prompt_injection_guard: bool = False
    refinement_enabled: bool = False
    refinement_model: str | None = None
    refinement_price_input: float | None = None
    refinement_price_output: float | None = None
    refinement_price_cached_input: float | None = None

    @property
    def max_calls_per_message(self) -> int:
        return 3 if self.refinement_enabled and self.provider != "mock" else 2

    @classmethod
    def from_env(cls):
        provider = os.environ.get("LLM_PROVIDER", "mock").strip().lower()
        if provider not in PROVIDER_DEFAULTS:
            raise ValueError("LLM_PROVIDER must be mock, deepseek, groq or gigachat")
        base_url, default_model = PROVIDER_DEFAULTS[provider]
        key_name = "GIGACHAT_API_KEY" if provider == "gigachat" else "LLM_API_KEY"
        key = os.environ.get(key_name, "").strip()
        if provider != "mock" and not key:
            raise ValueError(f"{key_name} is required for the selected provider")
        timeout = int(os.environ.get("LLM_TIMEOUT_SECONDS", "30"))
        if not 1 <= timeout <= 120:
            raise ValueError("LLM_TIMEOUT_SECONDS must be between 1 and 120")
        model = os.environ.get("LLM_MODEL", "").strip() or default_model
        refinement = env_switch("PGUARD_REFINEMENT")
        refinement_model = os.environ.get("LLM_REFINEMENT_MODEL", "").strip() or None
        models = {model, refinement_model} if refinement and refinement_model else {model}
        reasoning_effort = os.environ.get("LLM_REASONING_EFFORT", "").strip().lower() or None
        if provider == "gigachat" and reasoning_effort:
            raise ValueError("LLM_REASONING_EFFORT is not supported for GigaChat")
        for candidate in sorted(models):
            allowed_efforts = DEEPSEEK_EFFORTS if provider == "deepseek" else GROQ_EFFORTS
            if provider == "groq" and candidate in GROQ_STRICT_MODELS:
                allowed_efforts = GROQ_GPT_OSS_EFFORTS
            if reasoning_effort is not None and reasoning_effort not in allowed_efforts:
                choices = ", ".join(sorted(allowed_efforts))
                raise ValueError(f"LLM_REASONING_EFFORT for {candidate} must be one of {choices}")

        temperature = optional_sampling_value("LLM_TEMPERATURE", 2)
        top_p = optional_sampling_value("LLM_TOP_P", 1)
        if provider == "gigachat":
            temperature = 0.5 if temperature is None else temperature
            top_p = 0.95 if top_p is None else top_p
        if provider == "deepseek" and top_p == 0:
            raise ValueError("LLM_TOP_P must be greater than 0 for DeepSeek")
        structured = os.environ.get("LLM_STRUCTURED_OUTPUT", "").strip() or "json_object"
        if structured not in ("json_object", "json_schema"):
            raise ValueError("LLM_STRUCTURED_OUTPUT must be json_object or json_schema")
        if structured == "json_schema" and (provider != "groq" or not models <= GROQ_STRICT_MODELS):
            raise ValueError("LLM_STRUCTURED_OUTPUT=json_schema requires Groq GPT-OSS 20B or 120B for each model")
        return cls(
            provider, base_url, model, key, timeout,
            reasoning_effort=reasoning_effort, temperature=temperature, top_p=top_p,
            price_input=optional_price("LLM_PRICE_INPUT_PER_1M"),
            price_output=optional_price("LLM_PRICE_OUTPUT_PER_1M"),
            price_cached_input=optional_price("LLM_PRICE_CACHED_INPUT_PER_1M"),
            refinement_price_input=optional_price("LLM_REFINEMENT_PRICE_INPUT_PER_1M"),
            refinement_price_output=optional_price("LLM_REFINEMENT_PRICE_OUTPUT_PER_1M"),
            refinement_price_cached_input=optional_price("LLM_REFINEMENT_PRICE_CACHED_INPUT_PER_1M"),
            structured_output=structured, max_tokens=env_int("LLM_MAX_TOKENS", 2500 if provider == "gigachat" else None, 1),
            max_concurrency=env_int("LLM_MAX_CONCURRENCY", worker_concurrency(), 1),
            prompt_injection_guard=env_switch("PGUARD_PROMPT_INJECTION_GUARD"),
            refinement_enabled=refinement, refinement_model=refinement_model,
        )
