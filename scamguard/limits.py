"""Action caps with a circuit breaker, and the one-incident-per-hour dedupe."""

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field

# kind -> (limit, window seconds)
LIMITS: dict[str, tuple[int, float]] = {
    "delete": (30, 600.0),
    "timeout": (10, 3600.0),
    "kick": (3, 3600.0),
    "ban": (10, 3600.0),
}


@dataclass(slots=True)
class ActionLimiter:
    """Rolling-window caps on what the bot does to members.

    A breach does not just refuse the action: it trips the breaker, which forces the guild into
    shadow mode until a human resets it. Automatic recovery would resume whatever went wrong.
    """

    stamps: dict[str, list[float]] = field(default_factory=dict)
    tripped: str = ""
    clock: Callable[[], float] = field(default=time.time, repr=False)

    def try_take(self, kind: str) -> str | None:
        """Consume a slot; returns the refusal reason, or ``None`` when allowed."""
        if self.tripped:
            return f"circuit breaker tripped: {self.tripped}"
        limit, window = LIMITS[kind]
        now = self.clock()
        recent = [t for t in self.stamps.get(kind, []) if now - t <= window]
        if len(recent) >= limit:
            self.tripped = f"{len(recent)} {kind}s within {window / 60:.0f} minutes"
            self.stamps[kind] = recent
            return f"circuit breaker tripped: {self.tripped}"
        self.stamps[kind] = [*recent, now]
        return None

    def reset(self) -> None:
        """Operator decision, never a timer."""
        self.tripped = ""
        self.stamps.clear()

    def to_dict(self) -> dict[str, object]:
        """Return serialisable state for Red Config."""
        return {"stamps": self.stamps, "tripped": self.tripped}

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> "ActionLimiter":
        """Inverse of :meth:`to_dict`."""
        stamps = raw.get("stamps")
        tripped = raw.get("tripped")
        return cls(
            stamps=(
                {str(k): list(v) for k, v in stamps.items()}
                if isinstance(stamps, dict)
                else {}
            ),
            tripped=tripped if isinstance(tripped, str) else "",
        )


@dataclass(slots=True)
class IncidentDedupe:
    """Admit one incident per key per window; the rest of a burst is ``deduplicated``."""

    window: float = 3600.0
    max_keys: int = 10_000
    clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    _seen: OrderedDict[tuple[int, int], float] = field(
        default_factory=OrderedDict, init=False
    )

    def _prune(self, now: float) -> None:
        while self._seen and (
            len(self._seen) > self.max_keys
            or now - next(iter(self._seen.values())) > self.window
        ):
            self._seen.popitem(last=False)

    def admit(self, key: tuple[int, int]) -> bool:
        """Return ``True`` for the first incident of ``key`` within the window."""
        now = self.clock()
        self._prune(now)
        if key in self._seen:
            return False
        self._seen[key] = now
        return True

    def release(self, key: tuple[int, int]) -> None:
        """Forget ``key`` after a failed action so the next message may retry."""
        self._seen.pop(key, None)
