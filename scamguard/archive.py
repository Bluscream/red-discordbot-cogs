"""Short-lived in-memory archive of recent images per member, for ban reports.

Bounded three ways: messages per member, total bytes, and age. Nothing is written to disk.
"""

import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field

MESSAGES_PER_USER = 4
MAX_BYTES = 48 * 1024 * 1024
TTL = 15 * 60
RETAINED_TTL = 180 * 60
MAX_IMAGES_PER_REPORT = 8


@dataclass(slots=True)
class ArchivedMessage:
    """One message's downloaded images."""

    message_id: int
    channel_id: int
    at: float
    images: list[tuple[str, bytes]] = field(default_factory=list)
    retained: bool = False

    @property
    def size(self) -> int:
        """Bytes held."""
        return sum(len(b) for _, b in self.images)


class EvidenceArchive:
    """Per (guild, user) ring of recent messages that carried images."""

    def __init__(self, max_bytes: int = MAX_BYTES) -> None:
        """Create an empty archive."""
        self.max_bytes = max_bytes
        self._by_user: OrderedDict[tuple[int, int], deque[ArchivedMessage]] = (
            OrderedDict()
        )

    @property
    def bytes_held(self) -> int:
        """Total cached bytes."""
        return sum(m.size for ring in self._by_user.values() for m in ring)

    def add(
        self,
        guild_id: int,
        user_id: int,
        message_id: int,
        channel_id: int,
        name: str,
        data: bytes,
    ) -> None:
        """Remember one image of a message."""
        key = (guild_id, user_id)
        ring = self._by_user.pop(key, None) or deque(maxlen=MESSAGES_PER_USER)
        self._by_user[key] = ring
        msg = next((m for m in ring if m.message_id == message_id), None)
        if msg is None:
            msg = ArchivedMessage(message_id, channel_id, time.time())
            ring.append(msg)
        msg.images.append((name, data))
        self.sweep()

    def retain(self, guild_id: int, user_id: int) -> None:
        """Keep a detected member's images longer and out of size-pressure eviction."""
        for m in self._by_user.get((guild_id, user_id), ()):
            m.retained = True

    def is_retained(self, guild_id: int, user_id: int) -> bool:
        """Whether a member had a detection while their images were still held."""
        return any(m.retained for m in self._by_user.get((guild_id, user_id), ()))

    def images(self, guild_id: int, user_id: int) -> list[tuple[str, bytes]]:
        """Most recent images of a member, newest message first."""
        ring = self._by_user.get((guild_id, user_id), deque())
        out = [img for m in reversed(ring) for img in m.images]
        return out[:MAX_IMAGES_PER_REPORT]

    def forget(self, guild_id: int, user_id: int) -> None:
        """Drop a member's images (after a report is posted)."""
        self._by_user.pop((guild_id, user_id), None)

    def sweep(self, now: float | None = None) -> None:
        """Expire by age, then evict oldest unretained members until under the byte cap."""
        now = time.time() if now is None else now
        for key, ring in list(self._by_user.items()):
            for m in list(ring):
                if now - m.at > (RETAINED_TTL if m.retained else TTL):
                    ring.remove(m)
            if not ring:
                del self._by_user[key]
        total = self.bytes_held
        for key in list(self._by_user):
            if total <= self.max_bytes:
                return
            ring = self._by_user[key]
            if any(m.retained for m in ring):
                continue
            total -= sum(m.size for m in ring)
            del self._by_user[key]
        if total > self.max_bytes:
            for key in list(self._by_user):
                if total <= self.max_bytes:
                    break
                total -= sum(m.size for m in self._by_user.pop(key))
