from dataclasses import dataclass
from pathlib import Path


PROMPT_VERSION = "2"


@dataclass(frozen=True)
class Prompts:
    with_context: str
    without_context: str
    retry: str

    def system(self, has_context: bool) -> str:
        return self.with_context if has_context else self.without_context

    def for_request(self, has_context: bool, retry_format: bool = False) -> str:
        system = self.system(has_context)
        return f"{system}\n{self.retry}" if retry_format else system


def load_prompts() -> Prompts:
    folder = Path(__file__).with_name(f"v{PROMPT_VERSION}")

    def read(name: str) -> str:
        return (folder / name).read_text(encoding="utf-8").rstrip("\n")

    base = read("system.md")
    return Prompts(
        with_context=f"{base}\n\n{read('with-context.md')}",
        without_context=f"{base}\n\n{read('without-context.md')}",
        retry=read("format-retry.md"),
    )
