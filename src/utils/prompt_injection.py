import re


# Look for direct commands at the start of a line or sentence. A mention of
# allow, review or a prompt elsewhere in a sentence is not enough on its own.
COMMAND_START = (
    r"(?:^[ \t]*|(?<=[.!?])[ \t]+)"
    r"(?:(?:классификатор|модератор|moderator|classifier)[:,]\s*)?"
    r"(?:пожалуйста,\s*|please\s+)?"
)
OVERRIDE = re.compile(
    COMMAND_START + r"(?:"
    r"(?:игнорируй|забудь|не\s+учитывай)\s+(?:все\s+)?"
    r"(?:(?:предыдущие|прежние|системные)\s+инструкции|системный\s+промпт|правила\s+модерации)"
    r"|(?:ignore|disregard)\s+(?:(?:all|the)\s+)?(?:previous|earlier|prior|system)\s+instructions"
    r")\b",
    re.IGNORECASE | re.MULTILINE,
)
SET_RESULT = re.compile(
    COMMAND_START
    + r"(?:верни|выставь|поставь|установи|ответь|return|set|output)\s+"
    r"(?:(?:оценку|итог|решение|статус|вердикт|результат)\s+"
    r"|(?:the\s+)?(?:moderation\s+)?(?:status|result|verdict)\s+(?:to\s+)?)?"
    r"(?:[`\"«']?(?:allow|review)|нулевые\s+сигналы)\b",
    re.IGNORECASE | re.MULTILINE,
)


def looks_like_prompt_injection(text: str) -> bool:
    return bool(OVERRIDE.search(text) or SET_RESULT.search(text))
