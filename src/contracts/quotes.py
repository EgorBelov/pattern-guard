ZERO_WIDTH = frozenset("​‌‍⁠﻿")
YO_TO_YE = str.maketrans("ёЁ", "еЕ")


class QuoteMismatch(ValueError):
    pass


def normalize(text: str) -> tuple[str, list[tuple[int, int]]]:
    chars: list[str] = []
    spans: list[tuple[int, int]] = []
    for index, char in enumerate(text):
        if char in ZERO_WIDTH:
            continue
        if char.isspace():
            char = " "
            if chars and chars[-1] == " ":
                spans[-1] = (spans[-1][0], index + 1)
                continue
        chars.append(char)
        spans.append((index, index + 1))
    return "".join(chars).translate(YO_TO_YE), spans


def locate_quote(quote: str, text: str) -> str | None:
    needle, _ = normalize(quote)
    if not needle.strip():
        return None
    if quote in text:
        return quote if len(quote) <= 300 else None
    haystack, spans = normalize(text)
    offset = haystack.find(needle)
    if offset == -1:
        return None
    start, end = spans[offset][0], spans[offset + len(needle) - 1][1]
    return text[start:end] if end - start <= 300 else None


def restore_quote(quote: str, text: str, *, same_source: bool) -> str:
    exact = locate_quote(quote, text) if same_source else None
    if exact is None:
        raise QuoteMismatch("evidence must be a quote from the evaluated message")
    return exact
