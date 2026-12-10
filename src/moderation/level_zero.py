from contracts.models import LocalRuleMatch
from utils.domains import link_domains

from .profile import Profile, find_stop_words, normalize


def match_local_rules(text: str, profile: Profile) -> list[LocalRuleMatch]:
    rules = profile.level_zero
    if rules is None or not rules.enabled:
        return []

    matches = []
    if profile.attention.stop_words:
        matches.extend(
            LocalRuleMatch(kind="stop_word", value=word) for word in find_stop_words(text, profile.stop_words)
        )
    if rules.blocked_domains:
        hosts = link_domains(text)
        for rule in rules.blocked_domains:
            if rule.domain in hosts or (
                rule.include_subdomains and any(host.endswith(f".{rule.domain}") for host in hosts)
            ):
                matches.append(LocalRuleMatch(kind="blocked_domain", value=rule.domain))
    if rules.spam_templates:
        normalized = normalize(text)
        for template in rules.spam_templates:
            if normalized == template.text:
                matches.append(LocalRuleMatch(kind="known_spam_template", value=template.id))
    return matches
