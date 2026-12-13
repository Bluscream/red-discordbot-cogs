"""Text normalisation, keyword groups and the weighted text scorer."""

# The confusables table is made of look-alike characters on purpose.
# ruff: noqa: RUF001

import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from . import defaults
from .scoring import Evidence

MAX_INPUT = 8000
# Shorter squashed terms ("eth", "usd") would match inside ordinary words.
MIN_SQUASHED = 4
# Fuzzy (one-edit) matching is for OCR output, and only for terms long enough to stay specific.
MIN_FUZZY = 6

LEET_MAP = {
    "0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "8": "b",
    "$": "s", "@": "a", "!": "i", "|": "i", "+": "t", "(": "c",
}  # fmt: skip


def _build_confusables() -> dict[str, str]:
    """Visually confusable codepoints mapped to the Latin letter they read as.

    Deliberately narrow so legitimate non-Latin conversation is never turned into keyword hits.
    """
    groups = {
        "аА": "a", "вВ": "b", "сС": "c", "еЕѐёЁ": "e", "ѕЅ": "s", "іІїЇ": "i", "јЈ": "j",
        "кК": "k", "мМ": "m", "нН": "h", "оО": "o", "рР": "p", "тТ": "t", "уУўЎ": "y",
        "хХ": "x", "гГ": "r", "п": "n", "б": "6",
        "αΑ": "a", "βΒ": "b", "εΕ": "e", "ηΗ": "n", "ιΙ": "i", "κΚ": "k", "μΜ": "m",
        "νΝ": "v", "οΟ": "o", "ρΡ": "p", "σ": "o", "τΤ": "t", "υΥ": "u", "χΧ": "x",
        "ζΖ": "z",
        "հ": "h", "օ": "o", "Ꭰ": "d", "Ꮒ": "l", "Ꮞ": "p", "Ꮢ": "s",
        "łŁ": "l", "øØ": "o", "đĐ": "d", "ħĦ": "h", "ŧŦ": "t", "þÞ": "b", "ı": "i",
    }  # fmt: skip
    out = {ch: to for chars, to in groups.items() for ch in chars}
    out.update({chr(0xFF10 + i): str(i) for i in range(10)})
    return out


CONFUSABLES = _build_confusables()


@dataclass(frozen=True, slots=True)
class NormalizedText:
    """The three forms every scorer matches against, plus how much folding was needed."""

    plain: str
    leet: str
    squashed: str
    evasion_density: float


EMPTY = NormalizedText("", "", "", 0.0)


def _collapse_runs(text: str) -> str:
    """Keep at most two identical characters in a row: "freeeee" becomes "free"."""
    out: list[str] = []
    for ch in text:
        if len(out) >= 2 and out[-1] == ch and out[-2] == ch:  # noqa: PLR2004
            continue
        out.append(ch)
    return "".join(out)


def _is_token_char(ch: str) -> bool:
    return ch.isalnum() or ch in LEET_MAP


def _to_leet(plain: str) -> str:
    """Leet-fold only inside majority-alphabetic runs, so prices like "1000" stay intact."""
    chars = list(plain)
    i = 0
    while i < len(chars):
        if not _is_token_char(chars[i]):
            i += 1
            continue
        start = i
        letters = mappable = 0
        while i < len(chars) and _is_token_char(chars[i]):
            if chars[i].isalpha():
                letters += 1
            elif chars[i] in LEET_MAP:
                mappable += 1
            i += 1
        if letters > mappable:
            for j in range(start, i):
                chars[j] = LEET_MAP.get(chars[j], chars[j])
    return "".join(chars)


def squash(text: str) -> str:
    """Drop every separator so "f r e e  n i t r o" becomes "freenitro"."""
    return "".join(ch for ch in text if ch.isalnum())


def normalize(raw: str | None) -> NormalizedText:
    """Fold styling, confusables, zero-width tricks and repeated letters."""
    if not raw or not raw.strip():
        return EMPTY
    decomposed = unicodedata.normalize("NFKD", raw[:MAX_INPUT])
    out: list[str] = []
    substitutions = considered = 0
    for ch in decomposed:
        if unicodedata.category(ch) in {"Cf", "Cc", "Mn"} and ch not in "\n\t\r":
            substitutions += 1
            considered += 1
            continue
        folded = CONFUSABLES.get(ch)
        if folded is not None:
            out.append(folded)
            substitutions += 1
            considered += 1
            continue
        if not ch.isspace():
            considered += 1
        out.append(ch)
    plain = _collapse_runs("".join(out).lower())
    density = substitutions / considered if considered else 0.0
    return NormalizedText(plain, _to_leet(plain), squash(plain), density)


def levenshtein(a: str, b: str, max_distance: int) -> int:
    """Bounded edit distance; returns ``max_distance + 1`` once the bound is exceeded."""
    if abs(len(a) - len(b)) > max_distance:
        return max_distance + 1
    if not a or not b:
        return max(len(a), len(b))
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cur[j] = min(cur[j - 1] + 1, prev[j] + 1, prev[j - 1] + (ca != cb))
        if min(cur) > max_distance:
            return max_distance + 1
        prev = cur
    return min(prev[-1], max_distance + 1)


def _fuzzy_contains(haystack: str, needle: str) -> bool:
    """Whether some window of ``haystack`` is within one edit of ``needle`` (OCR only)."""
    for size in (len(needle) - 1, len(needle), len(needle) + 1):
        for i in range(len(haystack) - size + 1):
            if levenshtein(haystack[i : i + size], needle, 1) <= 1:
                return True
    return False


class KeywordGroup:
    """Terms matched on word boundaries (plain and leet) and as substrings of the squashed form."""

    def __init__(
        self,
        name: str,
        weight: float,
        terms: Iterable[str],
        regexes: Iterable[str] = (),
    ) -> None:
        """Compile the group."""
        self.name = name
        self.weight = weight
        clean = sorted({t.strip().lower() for t in terms if t.strip()})
        self._squashed = sorted(
            {s for t in clean if len(s := squash(t)) >= MIN_SQUASHED}
        )
        alternation = "|".join(map(re.escape, clean))
        self._word = (
            re.compile(rf"(?<![^\W_])(?:{alternation})(?![^\W_])") if clean else None
        )
        self._extra = [re.compile(r, re.IGNORECASE) for r in regexes]

    def match(self, text: NormalizedText, *, fuzzy: bool = False) -> list[str]:
        """Distinct matched terms."""
        found: list[str] = []
        if self._word:
            found += self._word.findall(text.plain)
            if text.leet != text.plain:
                found += self._word.findall(text.leet)
        for term in self._squashed:
            if term in text.squashed:
                found.append(term)
            elif (
                fuzzy
                and len(term) >= MIN_FUZZY
                and _fuzzy_contains(text.squashed, term)
            ):
                found.append(term + "~")
        for rx in self._extra:
            found += [m.group(0) for m in rx.finditer(text.plain)]
        return list(dict.fromkeys(m.lower() for m in found))


@dataclass(slots=True)
class TextScore:
    """Result of scoring one piece of text."""

    score: float = 0.0
    distinct_groups: int = 0
    evidence: list[Evidence] = field(default_factory=list)
    has_destination: bool = False
    negated: bool = False
    has_blocked_domain: bool = False


def _combo(distinct: int) -> float:
    """Two groups is ordinary chatter; three or more co-occurring is a scam poster."""
    return {0: 1.0, 1: 1.0, 2: 1.0, 3: 1.25}.get(distinct, 1.5)


@dataclass(frozen=True, slots=True)
class LinkResult:
    """What the link scorer reports back to the text scorer."""

    score: float
    detail: str
    blocked: bool


class TextScorer:
    """Weighted keyword groups plus links, an evasion bonus and the discussion caps."""

    def __init__(self, link_scorer: Callable[[str], LinkResult]) -> None:
        """Build groups from the built-in policy."""
        self._links = link_scorer
        self._groups = [KeywordGroup(*g) for g in defaults.KEYWORD_GROUPS]
        self._negations = [
            s for t in defaults.NEGATION_TERMS if len(s := squash(t)) >= MIN_SQUASHED
        ]

    def score(self, raw: str | None, *, fuzzy: bool = False) -> TextScore:
        """Score ``raw`` (message content or OCR output)."""
        text = normalize(raw)
        if not text.plain:
            return TextScore()
        evidence: list[Evidence] = []
        total = 0.0
        for group in self._groups:
            hits = group.match(text, fuzzy=fuzzy)
            if not hits:
                continue
            value = group.weight * min(1 + 0.15 * (len(hits) - 1), 1.5)
            total += value
            evidence.append(Evidence(group.name, ", ".join(hits[:6]), value))
        link = self._links(raw or "")
        if link.score > 0:
            total += link.score
            evidence.append(Evidence("link", link.detail, link.score))
        if text.evasion_density > defaults.EVASION_DENSITY_THRESHOLD:
            total += 10
            evidence.append(
                Evidence(
                    "evasion",
                    f"unicode substitution density {text.evasion_density:.0%}",
                    10,
                )
            )
        distinct = len(evidence)
        result = min(100.0, total * _combo(distinct))
        if distinct <= 1 and not link.blocked:
            result = min(result, defaults.SINGLE_GROUP_CAP)
        negated = any(n in text.squashed for n in self._negations)
        if negated:
            result = max(0.0, result - 30)
            evidence.append(Evidence("negation", "reads as a warning about scams", -30))
        layers = {e.layer for e in evidence}
        destination = link.score > 0 or bool(layers & {"action", "casino", "payout"})
        return TextScore(result, distinct, evidence, destination, negated, link.blocked)
