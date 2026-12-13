"""Per-account activity tracking and the behaviour gate."""

import hashlib
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field

from . import defaults

RING_SIZE = 16
MAX_TRACKED = 20_000
IDLE_SECONDS = 6 * 3600


@dataclass(slots=True)
class Activity:
    """Short history of one member in one guild."""

    ring: deque[tuple[int, float, str]] = field(
        default_factory=lambda: deque(maxlen=RING_SIZE)
    )
    messages_seen: int = 0
    posted_image: bool = False
    last_seen: float = 0.0
    heat_value: float = 0.0
    heat_at: float = 0.0

    def channels_within(
        self, window: float, now: float, content: str | None = None
    ) -> int:
        """Distinct channels posted in within ``window``, optionally with the same content."""
        return len(
            {
                ch
                for ch, at, h in self.ring
                if now - at <= window and (content is None or h == content)
            }
        )

    def heat(self, now: float) -> float:
        """Return detection heat after exponential decay."""
        if self.heat_value > 0 and now > self.heat_at:
            minutes = (now - self.heat_at) / 60
            self.heat_value *= 0.5 ** (minutes / defaults.HEAT_HALF_LIFE_MINUTES)
            self.heat_at = now
        return self.heat_value

    def add_heat(self, amount: float, now: float) -> None:
        """Raise heat after a detection."""
        self.heat_value = self.heat(now) + amount
        self.heat_at = now


class ActivityTracker:
    """Bounded LRU of :class:`Activity`; idle members are dropped."""

    def __init__(self, max_tracked: int = MAX_TRACKED) -> None:
        """Create an empty tracker."""
        self.max_tracked = max_tracked
        self._map: OrderedDict[tuple[int, int], Activity] = OrderedDict()

    def __len__(self) -> int:
        """Tracked members."""
        return len(self._map)

    def get(self, guild_id: int, user_id: int) -> Activity:
        """Activity for a member, created on first sight."""
        key = (guild_id, user_id)
        act = self._map.pop(key, None) or Activity()
        self._map[key] = act
        while len(self._map) > self.max_tracked:
            self._map.popitem(last=False)
        return act

    def sweep(self, now: float | None = None) -> int:
        """Drop members idle for longer than :data:`IDLE_SECONDS`."""
        now = time.time() if now is None else now
        stale = [k for k, a in self._map.items() if now - a.last_seen > IDLE_SECONDS]
        for k in stale:
            del self._map[k]
        return len(stale)


def content_key(content: str, attachment_names: list[str]) -> str:
    """Short hash of content plus attachment names, for same-content burst detection."""
    h = hashlib.blake2b(digest_size=8)
    h.update(content.strip().lower().encode())
    for name in sorted(attachment_names):
        h.update(b"\0" + name.lower().encode())
    return h.hexdigest()


@dataclass(frozen=True, slots=True)
class MessageFacts:
    """What the gate needs to know about a message and its author."""

    channel_id: int
    content: str
    attachment_names: list[str]
    image_count: int
    mentions_everyone: bool
    account_age_s: float
    joined_age_s: float | None
    role_count: int


@dataclass(slots=True)
class GateResult:
    """Behaviour score and the signals that produced it."""

    score: float
    signals: list[str]
    scan_images: bool
    run_ocr: bool


def evaluate(act: Activity, m: MessageFacts, now: float) -> GateResult:
    """Score how far this message deviates from normal, then record it.

    Deliberately not age-driven: compromised accounts are often years old with full roles, so
    tenure only ever gives a reduction a burst can override.
    """
    g = defaults.GATE
    day = 86400
    key = content_key(m.content, m.attachment_names)
    same = act.channels_within(g["same_content_window_seconds"], now, key) + 1
    burst = act.channels_within(g["burst_window_seconds"], now)
    first_image = m.image_count > 0 and not act.posted_image and act.messages_seen > 0
    seen = act.messages_seen
    act.ring.append((m.channel_id, now, key))
    act.messages_seen += 1
    act.posted_image |= m.image_count > 0
    act.last_seen = now
    rules: list[tuple[bool, str, str]] = [
        (same >= g["burst_channel_count"], "burst_same_content_multi_channel",
         f"same content in {same} channels"),
        (same < g["burst_channel_count"] <= burst, "burst_multi_channel",
         f"{burst} channels within {g['burst_window_seconds']}s"),
        (first_image, "first_ever_image", "first image seen from this account"),
        (m.image_count >= 3, "three_plus_images", f"{m.image_count} images"),  # noqa: PLR2004
        (m.image_count == 2, "two_images", "2 images"),  # noqa: PLR2004
        (m.mentions_everyone, "mentions_everyone", "mentions everyone/here"),
        (m.account_age_s < day, "account_under_1d", "account < 1d old"),
        (day <= m.account_age_s < 7 * day, "account_under_7d", "account < 7d old"),
        (7 * day <= m.account_age_s < 30 * day, "account_under_30d", "account < 30d old"),
        (m.joined_age_s is not None and m.joined_age_s < 3600, "join_under_1h",  # noqa: PLR2004
         "joined < 1h ago"),
        (m.joined_age_s is not None and 3600 <= m.joined_age_s < day, "join_under_24h",  # noqa: PLR2004
         "joined < 24h ago"),
        (m.role_count == 0, "no_roles", "no roles"),
        (m.account_age_s > g["established_min_days"] * day
         and seen > g["established_min_messages"], "established_reduction",
         "established member (reduction)"),
    ]  # fmt: skip
    score = 0.0
    signals: list[str] = []
    for hit, weight, label in rules:
        if hit:
            score += g[weight]
            signals.append(label)
    score = max(0.0, min(100.0, score))
    return GateResult(
        score,
        signals,
        scan_images=m.image_count > 0 and score >= g["threshold_image"],
        run_ocr=m.image_count > 0 and score >= g["threshold_ocr"],
    )
