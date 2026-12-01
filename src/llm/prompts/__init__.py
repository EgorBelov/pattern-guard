from pathlib import Path


PROMPT_VERSION = "1"


def load_prompts() -> tuple[str, str]:
    folder = Path(__file__).with_name(f"v{PROMPT_VERSION}")
    system = (folder / "system.md").read_text(encoding="utf-8")
    format_retry = (folder / "format-retry.md").read_text(encoding="utf-8").rstrip("\n")
    return system, f"{system}\n{format_retry}"
