"""Perceptual image hashes (dHash, aHash) and the moderator-taught hash store."""

import hashlib
import io
import json
import logging
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from PIL import Image, ImageOps

from . import defaults

log = logging.getLogger("red.blu.scamguard")

# Hashing happens on a 9x8 grid, so a 512px working copy loses nothing and bounds memory.
WORK_SIZE = 512
# A hash with fewer than 16 (or more than 48) of 64 bits set comes from a near-uniform image
# and would sit within a few bits of many unrelated pictures.
MIN_BITS = 16
MAX_BITS = 48
MAX_LABEL = 60


class ImageRejectedError(ValueError):
    """The image is too large, undecodable, or too plain to hash safely."""


def hamming(a: int, b: int) -> int:
    """Return the number of differing bits."""
    return (a ^ b).bit_count()


def is_degenerate(h: int) -> bool:
    """Nearly all bits set or clear: a near-uniform image that would match everything."""
    return not MIN_BITS <= h.bit_count() <= MAX_BITS


def _gray(img: Image.Image, size: tuple[int, int]) -> list[int]:
    return list(img.convert("L").resize(size, Image.Resampling.BOX).tobytes())


def dhash(img: Image.Image) -> int:
    """Difference hash: is each pixel brighter than its right neighbour (9x8 grid)."""
    px = _gray(img, (9, 8))
    h = 0
    for y in range(8):
        for x in range(8):
            if px[y * 9 + x] > px[y * 9 + x + 1]:
                h |= 1 << (y * 8 + x)
    return h


def ahash(img: Image.Image) -> int:
    """Average hash: is each pixel brighter than the mean (8x8 grid)."""
    px = _gray(img, (8, 8))
    mean = sum(px) / 64
    return sum(1 << i for i, v in enumerate(px) if v > mean)


def decode(data: bytes) -> Image.Image:
    """Decode the first frame of untrusted image bytes into a small RGB working copy."""
    if not data or len(data) > defaults.MAX_IMAGE_BYTES:
        msg = "image is empty or too large"
        raise ImageRejectedError(msg)
    try:
        opened = Image.open(io.BytesIO(data))
    except Exception as e:  # Pillow raises many types on hostile input
        msg = "image could not be decoded"
        raise ImageRejectedError(msg) from e
    if opened.width * opened.height > defaults.MAX_PIXELS:
        msg = "image has too many pixels"
        raise ImageRejectedError(msg)
    try:
        opened.seek(0)
        opened.draft("RGB", (WORK_SIZE, WORK_SIZE))
        img = ImageOps.exif_transpose(opened).convert("RGB")
        img.thumbnail((WORK_SIZE, WORK_SIZE), Image.Resampling.BILINEAR)
    except Exception as e:  # Pillow raises many types on hostile input
        msg = "image could not be decoded"
        raise ImageRejectedError(msg) from e
    return img


def variants(img: Image.Image) -> tuple[list[int], list[int]]:
    """Hashes of rotations, a mirror, small tilts and a 5% crop. Computed only when learning.

    The small-angle rotations matter most: these scams are often photos of a monitor.
    """
    d: list[int] = []
    a: list[int] = []
    shots = [
        img,
        img.transpose(Image.Transpose.ROTATE_90),
        img.transpose(Image.Transpose.ROTATE_180),
        img.transpose(Image.Transpose.ROTATE_270),
        img.transpose(Image.Transpose.FLIP_LEFT_RIGHT),
        img.rotate(-5, resample=Image.Resampling.BILINEAR, expand=True),
        img.rotate(5, resample=Image.Resampling.BILINEAR, expand=True),
    ]
    w, h = img.size
    if w > 20 and h > 20:  # noqa: PLR2004
        shots.append(img.crop((w // 20, h // 20, w - w // 20, h - h // 20)))
    for shot in shots:
        for value, bucket in ((dhash(shot), d), (ahash(shot), a)):
            if value not in bucket:
                bucket.append(value)
    return d, a


def score_for(d_distance: int, a_distance: int) -> float:
    """Map distances to a hash score.

    Only the two tightest dHash bands stand alone. The 78 band (the default ban score) and the
    55 band additionally need the average hash to agree.
    """
    dist = defaults.HASH_DISTANCES
    corroborated = a_distance <= dist[78] + 4
    for score in (100, 92):
        if d_distance <= dist[score]:
            return float(score)
    if d_distance <= dist[78] and corroborated:
        return 78.0
    if d_distance <= dist[55] and corroborated:
        return 55.0
    return 0.0


@dataclass(frozen=True, slots=True)
class Prepared:
    """Everything needed to store an image, computed off the event loop."""

    sha256: str
    dhashes: list[int]
    ahashes: list[int]


def prepare(data: bytes) -> Prepared:
    """Decode and fingerprint an image for learning. Blocking; run in an executor."""
    img = decode(data)
    if is_degenerate(dhash(img)):
        msg = "image is too plain to hash safely"
        raise ImageRejectedError(msg)
    d, a = variants(img)
    return Prepared(hashlib.sha256(data).hexdigest(), d, a)


def clean_label(label: str) -> str:
    """Strip characters that would break code blocks or ping anyone."""
    kept = "".join(c if c.isalnum() or c in "._-" else " " for c in label)
    return " ".join(kept.split())[:MAX_LABEL]


@dataclass(slots=True)
class HashEntry:
    """One learned image."""

    id: str
    label: str
    sha256: str
    dhashes: list[str]
    ahashes: list[str]
    added_by: int = 0
    added_at: float = field(default_factory=time.time)
    source_message_id: int = 0
    hits: int = 0
    last_hit: float | None = None
    enabled: bool = True

    def ints(self) -> tuple[list[int], list[int]]:
        """Hashes as integers."""
        return [int(x, 16) for x in self.dhashes], [int(x, 16) for x in self.ahashes]


@dataclass(frozen=True, slots=True)
class HashMatch:
    """Best stored match for an image."""

    entry: HashEntry
    d_distance: int
    a_distance: int
    score: float


class HashStore:
    """Learned image fingerprints for one guild, persisted as JSON with one backup.

    Not thread-safe: mutate and save only from the event loop.
    """

    def __init__(self, path: Path) -> None:
        """Load ``path``, falling back to the backup when it is unreadable."""
        self.path = path
        self.backup = path.with_suffix(".bak")
        self.entries: list[HashEntry] = []
        self.dirty = False
        self._index: list[tuple[HashEntry, list[int], list[int]]] = []
        for candidate in (path, self.backup):
            if not candidate.exists():
                continue
            try:
                raw = json.loads(candidate.read_text(encoding="utf-8"))
                self.entries = [HashEntry(**e) for e in raw]
                self._reindex()
                break
            except (OSError, ValueError, TypeError):
                log.exception("Could not read hash store %s", candidate.name)
        self._reindex()

    def _reindex(self) -> None:
        self._index = [(e, *e.ints()) for e in self.entries]

    def save(self) -> None:
        """Atomic replace, copying the previous generation to ``.bak`` first."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(e) for e in self.entries]), encoding="utf-8")
        if self.path.exists():
            shutil.copy2(self.path, self.backup)
        tmp.replace(self.path)
        self.dirty = False

    def flush(self) -> None:
        """Save if hit counters changed since the last save."""
        if self.dirty:
            self.save()

    def match(self, d: int, a: int) -> HashMatch | None:
        """Nearest enabled entry. Linear scan: thousands of entries is still microseconds."""
        if is_degenerate(d):
            return None
        best: HashMatch | None = None
        for entry, ds, as_ in self._index:
            if not entry.enabled or not ds:
                continue
            dd = min(hamming(d, x) for x in ds)
            if dd > defaults.HASH_DISTANCES[55]:
                continue
            ad = min((hamming(a, x) for x in as_), default=64)
            score = score_for(dd, ad)
            if score and (
                best is None or (score, -dd) > (best.score, -best.d_distance)
            ):
                best = HashMatch(entry, dd, ad, score)
        return best

    def insert(
        self, p: Prepared, label: str, added_by: int, source_message_id: int = 0
    ) -> HashEntry:
        """Store a prepared image, replacing an earlier copy of the same file."""
        if len(self.entries) >= defaults.MAX_HASH_ENTRIES and not self.find(
            p.sha256[:8]
        ):
            msg = f"the store is full ({defaults.MAX_HASH_ENTRIES} entries)"
            raise ImageRejectedError(msg)
        entry = HashEntry(
            id=p.sha256[:8],
            label=clean_label(label) or time.strftime("learned-%Y%m%d"),
            sha256=p.sha256,
            dhashes=[f"{x:016x}" for x in p.dhashes],
            ahashes=[f"{x:016x}" for x in p.ahashes],
            added_by=added_by,
            source_message_id=source_message_id,
        )
        self.entries = [e for e in self.entries if e.sha256 != p.sha256] + [entry]
        self._reindex()
        self.save()
        return entry

    def add(
        self, data: bytes, label: str, added_by: int, source_message_id: int = 0
    ) -> HashEntry:
        """Prepare and insert in one blocking call (tests and tools)."""
        return self.insert(prepare(data), label, added_by, source_message_id)

    def find(self, id_or_label: str) -> HashEntry | None:
        """Entry by id or label (case-insensitive)."""
        key = id_or_label.lower()
        return next((e for e in self.entries if key in {e.id, e.label.lower()}), None)

    def remove_where(
        self,
        *,
        id_or_label: str = "",
        source_message_id: int = 0,
        added_by: int | None = None,
    ) -> int:
        """Remove by id/label, or by source message (optionally only one teacher's entries)."""
        key = id_or_label.lower()

        def hit(e: HashEntry) -> bool:
            if key and key in {e.id, e.label.lower()}:
                return True
            return bool(
                source_message_id
                and e.source_message_id == source_message_id
                and added_by in (None, e.added_by)
            )

        keep = [e for e in self.entries if not hit(e)]
        removed = len(self.entries) - len(keep)
        if removed:
            self.entries = keep
            self._reindex()
            self.save()
        return removed

    def record_hit(self, entry: HashEntry) -> None:
        """Count a match; persisted by the next :meth:`flush`."""
        entry.hits += 1
        entry.last_hit = time.time()
        self.dirty = True

    def forget_user(self, user_id: int) -> None:
        """Drop the teaching moderator's ID from every entry."""
        changed = False
        for e in self.entries:
            if e.added_by == user_id:
                e.added_by = 0
                changed = True
        if changed:
            self.save()
