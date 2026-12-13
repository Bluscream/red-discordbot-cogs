"""Evidence records, tiers and the score combiner."""

from dataclasses import dataclass, field
from enum import IntEnum, StrEnum

from . import defaults


class Mode(StrEnum):
    """Enforcement mode for a guild."""

    SHADOW = "shadow"
    HASHONLY = "hashonly"
    FULL = "full"


class Tier(IntEnum):
    """Verdict severity."""

    CLEAN = 0
    WATCH = 1
    SUSPECT = 2
    SCAM = 3
    CERTAIN = 4


@dataclass(frozen=True, slots=True)
class Evidence:
    """One contributing signal."""

    layer: str
    detail: str
    score: float

    def __str__(self) -> str:
        """Human-readable one-liner."""
        return f"{self.layer}: {self.detail} ({self.score:+.0f})"


@dataclass(frozen=True, slots=True)
class Tiers:
    """Score cut-offs for each tier."""

    watch: float = 35
    suspect: float = 55
    scam: float = 75
    certain: float = 90

    def tier_for(self, score: float) -> Tier:
        """Map a combined score onto a tier."""
        for cut, tier in (
            (self.certain, Tier.CERTAIN),
            (self.scam, Tier.SCAM),
            (self.suspect, Tier.SUSPECT),
            (self.watch, Tier.WATCH),
        ):
            if score >= cut:
                return tier
        return Tier.CLEAN


@dataclass(slots=True)
class Verdict:
    """Final decision for one message."""

    score: float
    tier: Tier
    text: float = 0.0
    ocr: float = 0.0
    hash: float = 0.0
    gate: float = 0.0
    evidence: list[Evidence] = field(default_factory=list)
    demoted: bool = False
    escalated: bool = False


@dataclass(frozen=True, slots=True)
class Signals:
    """Inputs to :func:`combine`."""

    text: float = 0.0
    ocr: float = 0.0
    hash: float = 0.0
    gate: float = 0.0
    heat: float = 0.0
    has_destination: bool = True
    negated: bool = False
    has_blocked_domain: bool = False


def combine(
    s: Signals, tiers: Tiers, evidence: list[Evidence] | None = None
) -> Verdict:
    """Strongest content signal, plus a share of the second one and of behaviour.

    A moderator-taught hash must be able to convict on its own. Behaviour alone never can.
    """
    content = sorted((s.text, s.ocr, s.hash))
    primary, secondary = content[2], content[1]
    gate_multiplier = 1.0 if primary >= 25 else 0.3  # noqa: PLR2004
    score = max(
        0.0, min(100.0, primary + 0.35 * secondary + 0.30 * s.gate * gate_multiplier)
    )
    tier = tiers.tier_for(score)
    escalated = demoted = False
    if s.heat >= defaults.HEAT_ESCALATE_AT and Tier.CLEAN < tier < Tier.CERTAIN:
        tier = Tier(tier + 1)
        escalated = True
    hard = s.has_blocked_domain or s.hash >= defaults.CONFIDENT_HASH_SCORE
    normal_account = (
        s.hash < defaults.CONFIDENT_HASH_SCORE
        and s.gate < defaults.GATE["min_for_enforcement"]
    )
    discussion = not hard and (not s.has_destination or s.negated)
    if tier > Tier.WATCH and (normal_account or discussion):
        tier = Tier.WATCH
        demoted = True
    return Verdict(
        score,
        tier,
        s.text,
        s.ocr,
        s.hash,
        s.gate,
        list(evidence or []),
        demoted,
        escalated,
    )
