"""Best-effort replacement of common Russian full names and phone numbers."""

import re
from dataclasses import dataclass


MASKING_VERSION = 1  # Bump when rules or the provider's placeholders change.
_SPACE = r"[ \t  ]+"
_NAME = r"[А-ЯЁ][а-яё]+(?:[-‑][А-ЯЁ][а-яё]+)?"
_SURNAME = (
    r"(?:[А-ЯЁ][а-яё]+[-‑])?[А-ЯЁ][а-яё]*"
    r"(?:(?:ов|ёв|ев|ин|ын)(?:а|у|е|ым|ом|ой|ою)?|"
    r"(?:ск|цк)(?:ий|ая|ого|ому|им|ом|ой|ую)|енко|ко|ук|юк|ич|ых|их)"
)
_PATRONYMIC = r"[А-ЯЁ][а-яё]*(?:ич(?:а|у|ем|е)?|(?:овн|евн|ичн)(?:а|ы|е|у|ой|ою))"
_INITIALS = r"[А-ЯЁ]\.[ \t  ]*[А-ЯЁ]\."
_PHONE_SEP = r"[ \t  .\-‐‑–—]{0,3}"
_PATTERNS = re.compile(
    rf"(?P<PERSON>(?<!\w)(?<![А-Яа-яЁё][-‑])(?:{_SURNAME}{_SPACE}{_NAME}{_SPACE}{_PATRONYMIC}|"
    rf"{_NAME}{_SPACE}{_PATRONYMIC}{_SPACE}{_SURNAME}|"
    rf"{_INITIALS}[ \t  ]*{_NAME}|{_NAME}{_SPACE}{_INITIALS})(?!\w|[-‑][А-Яа-яЁё]))"
    rf"|(?P<PHONE>(?<![\w+])(?:\+7|[78]){_PHONE_SEP}(?:\([0-9]{{3}}\)|[0-9]{{3}})"
    rf"{_PHONE_SEP}[0-9]{{3}}{_PHONE_SEP}[0-9]{{2}}{_PHONE_SEP}[0-9]{{2}}(?!\w))"
)
_PLACEHOLDER = re.compile(r"<(?:PERSON|PHONE)_[0-9]+>")


@dataclass(frozen=True, repr=False)
class MaskedText:
    text: str
    # Each entry maps a boundary in the masked text to a boundary in the source.
    # Inside a placeholder there is no corresponding boundary.
    offsets: tuple[int | None, ...] = ()

    def original_quote(self, quote: str, original: str, *, max_length: int) -> str | None:
        """Map an already validated exact quote back to the original text."""
        if not self.offsets:
            return quote if len(quote) <= max_length else None
        start = self.text.find(quote)
        while start != -1:
            left, right = self.offsets[start], self.offsets[start + len(quote)]
            if left is not None and right is not None and right - left <= max_length:
                return original[left:right]
            start = self.text.find(quote, start + 1)
        return None


def mask_texts(texts: list[str]) -> list[MaskedText]:
    """Share aliases across one request and discard them after processing."""
    reserved = {token for text in texts for token in _PLACEHOLDER.findall(text)}
    aliases: dict[tuple[str, str], str] = {}
    counters = {"PERSON": 0, "PHONE": 0}
    result = []
    for text in texts:
        parts = []
        offsets: list[int | None] = [0]
        cursor = 0
        for match in _PATTERNS.finditer(text):
            start, end = match.span()
            kind, value = match.lastgroup, match.group()
            if kind == "PHONE":
                normalized = re.sub(r"[^0-9]", "", value)[1:]  # +7, 7 and 8 share an alias.
            else:
                normalized = "".join(value.casefold().replace(".", "").split())
            key = kind, normalized
            if key not in aliases:
                while True:
                    counters[kind] += 1
                    token = f"<{kind}_{counters[kind]}>"
                    if token not in reserved:
                        aliases[key] = token
                        break
            token = aliases[key]
            parts.extend((text[cursor:start], token))
            offsets.extend(range(cursor + 1, start + 1))
            offsets.extend([None] * (len(token) - 1))
            offsets.append(end)
            cursor = end
        if cursor:
            parts.append(text[cursor:])
            offsets.extend(range(cursor + 1, len(text) + 1))
            result.append(MaskedText("".join(parts), tuple(offsets)))
        else:
            result.append(MaskedText(text))
    return result
