import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Mapping

from pydantic import AfterValidator, ConfigDict, Field, ValidationError, create_model, field_validator, model_validator

from contracts.models import Contract, ExternalId, MessageText, SignalName, VerdictAction, nonblank
from registry import Registry, get_registry, registry_history
from settings import env_text
from utils.domains import canonical_domain


class UnknownProfile(Exception):
    pass


def stop_word(value: str) -> str:
    nonblank(value)
    value = value.strip()
    normalized = normalize(value)
    if not normalized or normalized == "*" or "*" in normalized[:-1]:
        raise ValueError("only a trailing * wildcard is supported")
    return value


StopWord = Annotated[str, Field(min_length=1, max_length=64), AfterValidator(stop_word)]
ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff"), None)


class AttentionRule(Contract):
    enabled: bool = True
    from_level: Annotated[int, Field(strict=True, ge=1, le=3)] = 1


class TopicAttentionRule(AttentionRule):
    from_level: Annotated[int, Field(strict=True, ge=1, le=2)] = 2


def build_attention_model(registry: Registry) -> type[Contract]:
    fields = {}
    for item in registry.classes:
        default = item.attention_default
        if item.scale == "binary":
            fields[item.code] = (bool, default.enabled)
        else:
            rule_type = TopicAttentionRule if item.scale == "ordinal_0_2" else AttentionRule
            fields[item.code] = (rule_type, rule_type(enabled=default.enabled, from_level=default.from_level))
    return create_model("Attention", __base__=Contract, **fields, stop_words=(bool, True))


Attention = build_attention_model(get_registry())


def normalize_template(value: str) -> str:
    return nonblank(normalize(value))


class BlockedDomain(Contract):
    domain: Annotated[str, Field(min_length=1, max_length=254), AfterValidator(canonical_domain)]
    include_subdomains: Annotated[bool, Field(strict=True)] = False


class SpamTemplate(Contract):
    id: ExternalId
    text: Annotated[MessageText, AfterValidator(normalize_template)]


class LevelZeroRules(Contract):
    enabled: Annotated[bool, Field(strict=True)] = False
    blocked_domains: list[BlockedDomain] = Field(default_factory=list, max_length=500)
    spam_templates: list[SpamTemplate] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def unique_rules(self):
        if len({rule.domain for rule in self.blocked_domains}) != len(self.blocked_domains):
            raise ValueError("duplicate blocked domain")
        if len({rule.id for rule in self.spam_templates}) != len(self.spam_templates):
            raise ValueError("duplicate spam template ID")
        if len({rule.text for rule in self.spam_templates}) != len(self.spam_templates):
            raise ValueError("duplicate normalized spam template")
        return self


class Profile(Contract):
    model_config = ConfigDict(hide_input_in_errors=True)
    attention: Attention = Field(default_factory=Attention)
    actions: dict[SignalName, list[VerdictAction]] | None = None
    stop_words: list[StopWord] = Field(default_factory=list, max_length=500)
    level_zero: LevelZeroRules | None = None

    @field_validator("actions")
    @classmethod
    def complete_actions(cls, value):
        if value is None:
            return None
        classes = {item.code: item for item in get_registry().classes}
        if set(value) != set(classes):
            raise ValueError("actions must cover every registry class")
        for code, actions in value.items():
            if len(actions) != classes[code].max_score:
                raise ValueError(f"actions for {code} must match its scale")
        return value

    @model_validator(mode="after")
    def unique_stop_words(self):
        seen = set()
        for word in self.stop_words:
            key = normalize(word)
            if key in seen:
                raise ValueError("duplicate stop word")
            seen.add(key)
        return self


# These levels were auto-deleted before actions became editable. They are also
# the defaults shown on the first edit of an older profile.
LEGACY_AUTO_DELETE_LEVELS = {
    "spam": frozenset({1}),
    "harassment": frozenset({2, 3}),
    "identity_attack": frozenset({2, 3}),
}


def legacy_actions(profile: Profile) -> dict[str, list[str]]:
    result = {}
    for item in get_registry().classes:
        rule = getattr(profile.attention, item.code)
        actions = []
        for level in range(1, item.max_score + 1):
            if item.scale == "binary":
                matched = bool(rule)
            else:
                matched = bool(rule.enabled and level >= rule.from_level)
            if not matched:
                actions.append("skip")
            elif level in LEGACY_AUTO_DELETE_LEVELS.get(item.code, ()):
                actions.append("delete")
            else:
                actions.append("review")
        result[item.code] = actions
    return result


def effective_actions(profile: Profile) -> dict[str, list[str]]:
    if profile.actions is not None:
        return {code: list(levels) for code, levels in profile.actions.items()}
    return legacy_actions(profile)


def active_codes(profile: Profile, registry: Registry) -> tuple[str, ...]:
    actions = effective_actions(profile)
    return tuple(code for code in registry.codes if any(level != "skip" for level in actions[code]))


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold().translate(ZERO_WIDTH)
    return " ".join(text.replace("ё", "е").split())


def find_stop_words(text: str, words: list[str]) -> list[str]:
    normalized = normalize(text)
    return [word for word in words if match_stop_word(normalized, word)]


def match_stop_word(text: str, word: str) -> bool:
    pattern, suffix = normalize(word), ""
    if pattern.endswith("*"):
        pattern, suffix = pattern[:-1], r"\w*"
    else:
        suffix = r"(?!\w)"
    return re.search(rf"(?<!\w){re.escape(pattern)}{suffix}", text) is not None


def digest(profile: Profile, *, exclude=None) -> str:
    document = json.dumps(
        profile.model_dump(mode="json", exclude_none=True, exclude=exclude), ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(document.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class LoadedProfile:
    id: str
    digest: str
    profile: Profile
    registry: Registry | None = None


def load_snapshot(profile_id: str, document: dict, fingerprint: str, registry: Registry) -> LoadedProfile:
    """Check the original digest before exposing a projection for editing."""
    current = get_registry()
    added = set(current.codes) - set(registry.codes)
    if added:
        # Rule snapshots are complete. Only extend a verified predecessor in memory.
        attention = document.get('attention')
        actions = document.get('actions')
        if not isinstance(attention, dict) or set(attention) != {*registry.codes, 'stop_words'}:
            raise UnknownProfile(profile_id)
        document = {**document, 'attention': dict(attention)}
        for item in current.classes:
            if item.code in added:
                document['attention'][item.code] = False if item.scale == 'binary' else {
                    'enabled': False, 'from_level': item.attention_default.from_level,
                }
        if actions is not None:
            if not isinstance(actions, dict) or set(actions) != set(registry.codes):
                raise UnknownProfile(profile_id)
            document['actions'] = {**actions, **{
                item.code: ['skip'] * item.max_score for item in current.classes if item.code in added
            }}
    try:
        profile = Profile.model_validate(document)
    except ValidationError:
        raise UnknownProfile(profile_id) from None
    if digest(profile, exclude={'attention': added, 'actions': added}) != fingerprint:
        raise UnknownProfile(profile_id)
    return LoadedProfile(profile_id, fingerprint, profile, registry)


def load_template(path: Path) -> Profile:
    raw = path.read_text(encoding="utf-8")
    if registry_history():
        document = json.loads(raw)
        actions = document.get("actions") if isinstance(document, dict) else None
        # A file is a template for new jobs. Only complete historical matrices
        # can be carried forward. The editor and incoming drafts stay strict.
        if isinstance(actions, dict) and any(
            set(actions) == set(previous.codes) for previous in registry_history().values()
        ):
            for item in get_registry().classes:
                actions.setdefault(item.code, ["skip"] * item.max_score)
            return Profile.model_validate(document)
    return Profile.model_validate_json(raw)


class ProfileStore:
    def __init__(self, profiles: Mapping[str, Profile] | None = None) -> None:
        documents = {"default": Profile()}
        documents.update(profiles or {})
        self._profiles = {
            profile_id: LoadedProfile(profile_id, digest(document), document)
            for profile_id, document in documents.items()
        }

    @classmethod
    def from_directory(cls, folder: Path | None) -> "ProfileStore":
        profiles = {}
        if folder is not None and folder.is_dir():
            for path in sorted(folder.glob("*.json")):
                profiles[path.stem] = load_template(path)
        return cls(profiles)

    @classmethod
    def from_env(cls) -> "ProfileStore":
        raw = env_text("PGUARD_PROFILES_DIR", "profiles").strip()
        return cls.from_directory(Path(raw) if raw else None)

    def ids(self) -> list[str]:
        return sorted(self._profiles)

    def resolve(self, profile_id: str) -> LoadedProfile:
        try:
            return self._profiles[profile_id]
        except KeyError:
            raise UnknownProfile(profile_id) from None
