import os
import tomllib
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Annotated, Literal, Self

from dotenv.parser import parse_stream
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    NegativeInt,
    PositiveInt,
    SecretStr,
    field_validator,
    model_validator,
)

APP_DIR = Path(__file__).resolve().parents[2]
PRIVATE_NETWORKS = tuple(
    ip_network(block)
    for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)


class ConfigError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Service(Section):
    url: HttpUrl
    profile_id: str = Field(pattern=r"\S", max_length=128)

    @field_validator("url")
    @classmethod
    def validate_url(cls, url: HttpUrl) -> HttpUrl:
        if any(value is not None for value in (url.username, url.password, url.query, url.fragment)):
            raise ValueError("invalid_url")
        if url.scheme == "http":
            host = url.host.strip("[]")
            try:
                address = ip_address(host)
            except ValueError:
                # Single-label service names in a private container network.
                if "." in host or ":" in host:
                    raise ValueError("https_required") from None
            else:
                if not address.is_loopback and not any(address in net for net in PRIVATE_NETWORKS):
                    raise ValueError("https_required")
        return url


class Telegram(Section):
    bot_id: PositiveInt
    registration: Literal["private", "invite", "public"] = "private"
    max_sources_per_owner: int = Field(default=5, ge=1, le=100)
    owner_id: PositiveInt | None = None
    administrators: list[PositiveInt] = Field(default_factory=list)
    channel_id: NegativeInt | None = None
    discussion_chat_id: NegativeInt | None = None
    moderators: list[PositiveInt] = Field(default_factory=list)
    reviewers: list[PositiveInt] = Field(default_factory=list)

    def configured_operator(self, user_id):
        return user_id == self.owner_id or user_id in self.administrators

    @model_validator(mode="after")
    def check_roles_and_chats(self) -> Self:
        if self.channel_id is not None or self.discussion_chat_id is not None:
            if not self.channel_id or not self.discussion_chat_id or self.channel_id == self.discussion_chat_id:
                raise ValueError("invalid_pair")
            if not self.moderators:
                raise ValueError("missing_moderators")
            self.owner_id = self.owner_id or self.moderators[0]
        if not self.owner_id and self.registration == "private":
            raise ValueError("missing_owner")
        operators = {self.owner_id or 0, *self.administrators, *self.moderators}
        if max(self.bot_id, *operators, *self.reviewers) >= 2**63 or min(self.channel_id or 0, self.discussion_chat_id or 0) <= -2**63:
            raise ValueError("invalid_id")
        if self.bot_id in self.reviewers or not operators.isdisjoint(self.reviewers):
            raise ValueError("role_overlap")
        return self


Fraction = Annotated[float, Field(ge=0, le=1)]


class AuditFractions(Section):
    audit_allow_fraction: Fraction = 0.05
    audit_review_fraction: Fraction = 0.20


class Behavior(AuditFractions):
    moderate_channel_posts: bool
    moderate_comments: bool
    deletion_enabled: bool = False
    mode: Literal["moderator_confirm"]
    retention_days: PositiveInt
    stall_minutes: PositiveInt


class Settings(Section):
    service: Service
    telegram: Telegram
    behavior: Behavior


class Config(Section):
    settings: Settings
    bot_token: SecretStr
    api_key: SecretStr
    rules_key: SecretStr | None = None
    database_url: SecretStr


def load_config(directory: Path = APP_DIR) -> Config:
    try:
        with (directory / "config.toml").open("rb") as stream:
            settings = Settings.model_validate(tomllib.load(stream))
        local = read_local_env(directory)
        url = os.environ.get('PGUARD_API_URL', local.get('PGUARD_API_URL'))
        if url is not None:
            settings.service = Service(url=url, profile_id=settings.service.profile_id)
    except FileNotFoundError:
        raise ConfigError("missing_config") from None
    except (OSError, ValueError, RecursionError, OverflowError):
        raise ConfigError("invalid_config") from None

    api_key = secret("PGUARD_API_KEY", local)
    editor = (os.environ.get('PGUARD_RULES_KEY', local.get('PGUARD_RULES_KEY')) or '').strip()
    if editor and (len(editor.encode()) < 32 or editor == api_key.get_secret_value().strip()):
        raise ConfigError('invalid_rules_key')
    return Config(
        settings=settings,
        bot_token=secret("TG_BOT_TOKEN", local),
        api_key=api_key, rules_key=SecretStr(editor) if editor else None,
        database_url=secret("TG_DATABASE_URL", local),
    )


def read_local_env(directory: Path = APP_DIR) -> dict[str, str | None]:
    local = {}
    try:
        # Parse directly to reject broken lines without logging parser diagnostics.
        with (directory / ".env").open(encoding="utf-8") as stream:
            for binding in parse_stream(stream):
                if binding.error:
                    raise ConfigError("invalid_env")
                if binding.key:
                    local[binding.key] = binding.value
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError):
        raise ConfigError("invalid_env") from None

    return local


def secret(name: str, local: dict[str, str | None]) -> SecretStr:
    value = os.environ.get(name, local.get(name))
    if not value or not value.strip():
        raise ConfigError(f"missing_{name.lower()}")
    return SecretStr(value)


def load_database_url(directory: Path = APP_DIR) -> SecretStr:
    return secret("TG_DATABASE_URL", read_local_env(directory))
