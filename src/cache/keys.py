import hashlib
import json

from contracts.models import VERDICT_SCHEMA_VERSION, MessageWithContext
from llm.gateway import Gateway
from llm.prompts import PROMPT_VERSION
from utils.masking import MASKING_VERSION


def signals_cache_key(message: MessageWithContext, gateway: Gateway) -> str:
    settings = gateway.settings
    has_context = bool(message.context)
    document = {
        "text": message.text,
        "context": [entry.text for entry in message.context],
        "has_context": has_context,
        "provider": settings.provider,
        "model": settings.model,
        "prompt_version": PROMPT_VERSION,
        "prompt_digest": hashlib.sha256(gateway.prompts.for_request(has_context, True).encode()).hexdigest(),
        "registry_digest": gateway.registry.digest,
        "schema_version": VERDICT_SCHEMA_VERSION,
        "masking_version": MASKING_VERSION,
        "reasoning_effort": settings.reasoning_effort,
        "temperature": settings.temperature,
        "top_p": settings.top_p,
        "structured_output": settings.structured_output,
        "max_tokens": settings.max_tokens,
    }
    canonical = json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()
