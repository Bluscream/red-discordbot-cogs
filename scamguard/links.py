"""URL extraction, link scoring and the remote scam-domain blocklist."""

import contextlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from . import defaults
from .text import LinkResult, levenshtein

URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s<>\"'`\])]+"
    r"|(?<![\w@.])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}(?:/[^\s<>\"'`\])]*)?",
    re.IGNORECASE,
)
IP_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def _host_of(candidate: str) -> str | None:
    if "://" not in candidate:
        candidate = "http://" + candidate
    try:
        host = (urlsplit(candidate).hostname or "").lower()
    except ValueError:
        return None
    host = host.removeprefix("www.")
    if not host or "." not in host:
        return None
    with contextlib.suppress(UnicodeError):
        host = host.encode("idna").decode("ascii")
    return host


def extract_hosts(raw: str) -> list[str]:
    """Distinct hostnames in ``raw``, lowercased, ``www.`` stripped, IDN as punycode."""
    hosts: list[str] = []
    for m in URL_RE.finditer(raw):
        host = _host_of(m.group(0).strip().rstrip(".,)]!?;:"))
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def clean_domain(raw: str | None) -> str | None:
    """Normalise one blocklist line; ``None`` for comments and junk."""
    if not raw:
        return None
    s = raw.strip().strip('",').lower()
    if not s or s.startswith(("#", "//")):
        return None
    if "://" in s:
        try:
            s = urlsplit(s).hostname or ""
        except ValueError:
            return None
    s = s.removeprefix("www.")
    return s if "." in s and " " not in s else None


def parse_feed(url: str, body: str) -> set[str]:
    """Parse a plain-text (one per line) or JSON (array, or object of arrays) feed."""
    out: set[str] = set()
    items: list[object]
    if url.lower().endswith(".json"):
        try:
            root = json.loads(body)
        except json.JSONDecodeError:
            return out
        if isinstance(root, dict):
            items = [v for arr in root.values() if isinstance(arr, list) for v in arr]
        elif isinstance(root, list):
            items = root
        else:
            items = []
    else:
        items = list(body.splitlines())
    for item in items:
        if isinstance(item, str) and (d := clean_domain(item)):
            out.add(d)
    return out


class DomainBlocklist:
    """Known scam domains; the on-disk cache stays authoritative when a refresh fails."""

    def __init__(self, cache: Path | None = None) -> None:
        """Load the cache if there is one."""
        self.cache = cache
        self.domains: frozenset[str] = frozenset()
        self.sources: dict[str, int] = {}
        if cache and cache.exists():
            lines = cache.read_text(encoding="utf-8").splitlines()
            self.domains = frozenset(d for line in lines if (d := clean_domain(line)))

    def __len__(self) -> int:
        """Return the number of domains."""
        return len(self.domains)

    def __contains__(self, host: str) -> bool:
        """Match the host or any parent domain."""
        parts = host.split(".")
        return any(".".join(parts[i:]) in self.domains for i in range(len(parts) - 1))

    def replace(self, domains: set[str], sources: dict[str, int]) -> bool:
        """Swap in a freshly fetched set.

        Keeps the old list when the fetch is empty or less than half its size, which points at
        a broken or truncated feed rather than a real cleanup.
        """
        if not domains or len(domains) < len(self.domains) // 2:
            return False
        self.domains = frozenset(sorted(domains)[: defaults.BLOCKLIST_MAX_DOMAINS])
        self.sources = sources
        if self.cache:
            tmp = self.cache.with_suffix(".tmp")
            tmp.write_text("\n".join(sorted(self.domains)), encoding="utf-8")
            tmp.replace(self.cache)
        return True


class LinkScorer:
    """Scores hosts: allowlist, blocklist, raw IP, punycode, abuse TLD, shortener, typosquat."""

    def __init__(self, blocklist: DomainBlocklist) -> None:
        """Use the built-in lists plus ``blocklist``."""
        self.blocklist = blocklist
        self.w = defaults.LINK_WEIGHTS
        self.allowed = frozenset(defaults.ALLOWED_DOMAINS)

    def __call__(self, raw: str) -> LinkResult:
        """Score the riskiest host in ``raw``."""
        best, detail, blocked = 0.0, "", False
        for host in extract_hosts(raw):
            score, why, is_blocked = self.score_host(host)
            blocked |= is_blocked
            if score > best:
                best, detail = score, f"{host} ({why})"
        return LinkResult(min(best, self.w["cap"]), detail, blocked)

    def is_allowed(self, host: str) -> bool:
        """Allowlisted host or subdomain of one."""
        return host in self.allowed or any(host.endswith("." + a) for a in self.allowed)

    def score_host(self, host: str) -> tuple[float, str, bool]:
        """Score one host. Allowlisted hosts contribute nothing at all."""
        if self.is_allowed(host):
            return 0.0, "allowlisted", False
        score = self.w["any_url"]
        if host in self.blocklist:
            return score + self.w["blocklisted"], "known scam domain", True
        reasons: list[str] = []
        tld = host.rsplit(".", 1)[-1]
        checks = (
            (bool(IP_RE.match(host)), "raw_ip", "raw IP"),
            ("xn--" in host, "punycode", "punycode"),
            (tld in defaults.ABUSE_TLDS, "abuse_tld", f".{tld}"),
            (host in defaults.SHORTENERS, "shortener", "shortener"),
        )
        for hit, key, why in checks:
            if hit:
                score += self.w[key]
                reasons.append(why)
        if target := typosquat_target(host):
            score += self.w["typosquat"]
            reasons.append(f"typosquat of {target}")
        return score, "; ".join(reasons) or "unrecognised domain", False


def typosquat_target(host: str) -> str | None:
    """Brand a host imitates: near-miss, brand plus token, or brand hoisted into a subdomain."""
    labels = host.split(".")
    registrable = labels[-2] if len(labels) >= 2 else host  # noqa: PLR2004
    for brand in defaults.TYPOSQUAT_TARGETS:
        if registrable == brand:
            continue
        if (
            levenshtein(registrable, brand, 2) <= 2  # noqa: PLR2004
            or brand in registrable
            or brand in labels[:-2]
        ):
            return brand
    return None
