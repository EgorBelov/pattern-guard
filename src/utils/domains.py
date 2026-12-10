import re
from urllib.parse import urlsplit

import idna


HTTP_LINK = re.compile(r'(?<![\w.+-])https?://[^\s<>"«»`]+', re.IGNORECASE)


def canonical_domain(value: str) -> str:
    """Normalize a DNS domain, not a URL, IP address or wildcard."""
    try:
        domain = idna.encode(value, uts46=True, std3_rules=True).decode('ascii').removesuffix('.')
    except idna.IDNAError:
        raise ValueError('expected a DNS domain without a scheme, port or wildcard') from None
    if '.' not in domain or domain.rsplit('.', 1)[-1].isdigit():
        raise ValueError('expected a DNS domain with at least two labels')
    return domain


def link_domains(text: str) -> set[str]:
    """Read hostnames from explicit HTTP(S) links without opening them."""
    domains = set()
    for match in HTTP_LINK.finditer(text):
        try:
            link = urlsplit(match.group().rstrip('.,;!?)]}'))
            host = link.hostname
            if not host or '\\' in link.netloc:
                continue
            # Accessing port also rejects malformed authorities with invalid ports.
            _ = link.port
            domains.add(canonical_domain(host))
        except ValueError:
            continue
    return domains
