"""Image download, hashing and OCR for one message, off the event loop."""

import asyncio
import functools
import logging
import time
from dataclasses import dataclass, field
from pathlib import PurePath

import discord
from PIL import Image

from . import defaults, ocr
from .archive import EvidenceArchive
from .phash import HashStore, ImageRejectedError, ahash, decode, dhash, prepare
from .scoring import Evidence
from .text import TextScorer

log = logging.getLogger("red.blu.scamguard")
IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})


def is_image(a: discord.Attachment) -> bool:
    """Attachment looks like an image."""
    if a.content_type and a.content_type.startswith("image/"):
        return True
    return PurePath(a.filename).suffix.lower() in IMAGE_EXTS


def message_images(message: discord.Message) -> list[discord.Attachment]:
    """Image attachments of a message, including forwarded ones."""
    atts = list(message.attachments)
    for snap in getattr(message, "message_snapshots", None) or []:
        atts += snap.attachments
    return [a for a in atts if is_image(a)]


@dataclass(slots=True)
class ImageScan:
    """Outcome of scanning a message's images."""

    hash_score: float = 0.0
    matches: list[dict[str, object]] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    considered: int = 0
    fetched: int = 0
    rejected: int = 0
    ocr_runs: int = 0
    has_destination: bool = False
    has_blocked_domain: bool = False


def _hash_bytes(data: bytes) -> tuple[int, int, Image.Image]:
    img = decode(data)
    return dhash(img), ahash(img), img


def _too_big(att: discord.Attachment) -> bool:
    pixels = (att.width or 0) * (att.height or 0)
    return att.size > defaults.MAX_IMAGE_BYTES or pixels > defaults.MAX_PIXELS


async def _ocr(
    img: Image.Image, scorer: TextScorer, lock: asyncio.Semaphore, result: ImageScan
) -> None:
    loop = asyncio.get_running_loop()
    async with lock:
        text = await loop.run_in_executor(None, ocr.read_text, img)
        result.ocr_runs += 1
        if not text:
            return
        # Fuzzy matching is only worth its cost when OCR can actually move the score.
        score = functools.partial(scorer.score, text, fuzzy=defaults.OCR_WEIGHT > 0)
        scored = await loop.run_in_executor(None, score)
    result.has_destination |= scored.has_destination
    result.has_blocked_domain |= scored.has_blocked_domain
    if scored.score > 0:
        result.evidence.append(
            Evidence(
                "ocr",
                f"text scored {scored.score:.0f} (weight {defaults.OCR_WEIGHT:g})",
                scored.score * defaults.OCR_WEIGHT,
            )
        )


async def scan_images(
    attachments: list[discord.Attachment],
    store: HashStore,
    archive: EvidenceArchive,
    key: tuple[int, int, int, int],
    *,
    scorer: TextScorer | None,
    ocr_lock: asyncio.Semaphore,
    record_hits: bool = True,
) -> ImageScan:
    """Hash every image against ``store``; OCR only when no confident hash and ``scorer`` set.

    ``key`` is ``(guild_id, user_id, message_id, channel_id)`` for the evidence archive. One bad
    image never stops the others from being scanned.
    """
    loop = asyncio.get_running_loop()
    result = ImageScan()
    for att in attachments:
        result.considered += 1
        if _too_big(att):
            result.rejected += 1
            continue
        try:
            data = await att.read()
            d, a, img = await loop.run_in_executor(None, _hash_bytes, data)
        except (discord.HTTPException, ImageRejectedError):
            result.rejected += 1
            continue
        except Exception:
            log.exception("Unexpected error while hashing an attachment")
            result.rejected += 1
            continue
        result.fetched += 1
        archive.add(key[0], key[1], key[2], key[3], att.filename, data)
        match = store.match(d, a)
        if match:
            result.matches.append(
                {"id": match.entry.id, "d": match.d_distance, "a": match.a_distance}
            )
            if match.score > result.hash_score:
                result.hash_score = match.score
                if record_hits:
                    store.record_hit(match.entry)
                result.evidence.append(
                    Evidence(
                        "hash",
                        f"matches {match.entry.id} (distance {match.d_distance})",
                        match.score,
                    )
                )
        if scorer is not None and result.hash_score < defaults.CONFIDENT_HASH_SCORE:
            await _ocr(img, scorer, ocr_lock, result)
    return result


async def learn(
    store: HashStore,
    lock: asyncio.Lock,
    attachments: list[discord.Attachment],
    actor: int,
    source: int,
    label: str,
) -> tuple[int, int]:
    """Teach every image attachment; returns ``(learned, skipped)``.

    Fingerprinting runs in an executor; the store is only touched on the loop under ``lock``.
    """
    learned = skipped = 0
    loop = asyncio.get_running_loop()
    for att in attachments:
        if not is_image(att) or _too_big(att):
            skipped += 1
            continue
        try:
            prepared = await loop.run_in_executor(None, prepare, await att.read())
            async with lock:
                store.insert(
                    prepared, f"{label}-{time.strftime('%Y%m%d-%H%M')}", actor, source
                )
            learned += 1
        except (discord.HTTPException, ImageRejectedError):
            skipped += 1
        except Exception:
            log.exception("Unexpected error while learning an attachment")
            skipped += 1
    return learned, skipped
