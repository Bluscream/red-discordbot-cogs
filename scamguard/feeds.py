"""Download the remote scam-domain feeds."""

import logging

import aiohttp

from . import defaults
from .links import parse_feed

log = logging.getLogger("red.blu.scamguard")
MAX_FEED_BYTES = 20 * 1024 * 1024


class FeedTooLargeError(Exception):
    """A feed exceeded :data:`MAX_FEED_BYTES`; a truncated list must not be used."""


async def _download(session: aiohttp.ClientSession, url: str) -> bytes:
    body = bytearray()
    async with session.get(url) as resp:
        resp.raise_for_status()
        async for chunk in resp.content.iter_chunked(64 * 1024):
            body += chunk
            if len(body) > MAX_FEED_BYTES:
                raise FeedTooLargeError
    return bytes(body)


async def fetch_feeds() -> tuple[set[str], dict[str, int]]:
    """Return every domain found and a per-feed count (``-1`` for a failed feed)."""
    found: set[str] = set()
    sources: dict[str, int] = {}
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for url in defaults.BLOCKLIST_URLS:
            try:
                body = await _download(session, url)
            except (aiohttp.ClientError, TimeoutError, FeedTooLargeError) as e:
                log.warning("Blocklist fetch failed for %s: %s", url, type(e).__name__)
                sources[url] = -1
                continue
            got = parse_feed(url, body.decode("utf-8", "replace"))
            sources[url] = len(got)
            found |= got
    return found, sources
