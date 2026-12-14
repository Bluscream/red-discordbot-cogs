"""Lookup commands from the seenbook server: one command stream, deduplicated and spaced lookups.

Opening a person's page in seenbook asks the connected clients to look that person's accounts up
again. The answer is not a reply: the client fetches the profile and sends it as an ordinary event
batch. This module only receives and schedules; the caller supplies the lookup itself.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

import aiohttp
from yarl import URL

from .seenbook import Settings, now_ms

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable

BASE_BACKOFF: Final = 5.0
MAX_BACKOFF: Final = 300.0
# The server pings every ~25 s; a stream that is silent for longer than this is dead.
STREAM_TIMEOUT: Final = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=90)
GUARD_MS: Final = 600_000
SPACING_SECONDS: Final = 3.0
MAX_PENDING: Final = 200
REMEMBERED_IDS: Final = 1000
HTTP_OK: Final = 200


@dataclass(frozen=True, slots=True)
class LookupRequest:
    """A lookup_account command."""

    id: str
    platform: str
    account_id: str
    username: str | None


def parse_command(data: str) -> LookupRequest | None:
    """Read a ClientCommand. Anything that isn't a well-formed lookup_account is None."""
    try:
        raw = json.loads(data)
    except ValueError:
        return None
    if not isinstance(raw, dict) or raw.get("type") != "lookup_account":
        return None
    command_id, account = raw.get("id"), raw.get("account")
    if not isinstance(command_id, str) or not isinstance(account, dict):
        return None
    platform, account_id = account.get("platform"), account.get("id")
    if (
        not isinstance(platform, str)
        or not isinstance(account_id, str)
        or not account_id
    ):
        return None
    username = account.get("username")
    return LookupRequest(
        command_id,
        platform,
        account_id,
        username if isinstance(username, str) else None,
    )


@dataclass(slots=True)
class SseParser:
    """Turns Server-Sent Events lines into (event, data) pairs."""

    event: str = ""
    data: list[str] = field(default_factory=list)

    def feed(self, line: str) -> tuple[str, str] | None:
        """Take one line without its line ending; return a message when a blank line ends one."""
        if not line:
            message = (
                (self.event or "message", "\n".join(self.data)) if self.data else None
            )
            self.event, self.data = "", []
            return message
        if line.startswith(":"):
            return None
        name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if name == "event":
            self.event = value
        elif name == "data":
            self.data.append(value)
        return None


def backoff(failures: int) -> float:
    """Seconds to wait before reconnecting after this many failures in a row."""
    return float(min(MAX_BACKOFF, BASE_BACKOFF * 2**failures))


class StreamError(Exception):
    """The server refused the command stream."""


@dataclass(slots=True)
class Lookups:
    """Holds the command stream while configured and runs lookups one at a time."""

    session: aiohttp.ClientSession
    log: logging.Logger
    platform: str
    lookup: Callable[[LookupRequest], Awaitable[None]]
    spacing: float = SPACING_SECONDS
    guard_ms: int = GUARD_MS
    settings: Settings = field(default_factory=Settings)
    connected: bool = False
    status: str = "Not listening."
    failures: int = 0
    seen_ids: deque[str] = field(default_factory=lambda: deque(maxlen=REMEMBERED_IDS))
    last_lookup: dict[str, int] = field(default_factory=dict)
    pending: asyncio.Queue[LookupRequest] = field(
        default_factory=lambda: asyncio.Queue(MAX_PENDING)
    )
    tasks: list[asyncio.Task[None]] = field(default_factory=list)

    @property
    def running(self) -> bool:
        """Whether the stream and the worker are running."""
        return bool(self.tasks)

    def configure(self, settings: Settings, *, enabled: bool) -> None:
        """Start, restart or stop to match the settings. Unchanged settings keep the stream."""
        want = enabled and settings.ready
        if (
            want
            and self.running
            and settings.server_url == self.settings.server_url
            and settings.token == self.settings.token
        ):
            return
        self.stop()
        self.settings = settings
        if want:
            loop = asyncio.get_running_loop()
            self.tasks = [
                loop.create_task(self._connect_loop()),
                loop.create_task(self._work()),
            ]
        else:
            self.status = "Off." if not enabled else "Not listening: no url or token."

    def stop(self) -> None:
        """Close the stream and drop waiting lookups."""
        for task in self.tasks:
            task.cancel()
        self.tasks = []
        self.connected = False
        while not self.pending.empty():
            self.pending.get_nowait()

    def accept(self, request: LookupRequest, now: int) -> bool:
        """Queue a lookup for this platform, at most once per command and per account per guard."""
        if request.platform != self.platform or request.id in self.seen_ids:
            return False
        self.seen_ids.append(request.id)
        last = self.last_lookup.get(request.account_id)
        if last is not None and now - last < self.guard_ms:
            return False
        if len(self.last_lookup) >= MAX_PENDING * 10:
            self.last_lookup = {
                k: v for k, v in self.last_lookup.items() if now - v < self.guard_ms
            }
        try:
            self.pending.put_nowait(request)
        except asyncio.QueueFull:
            self.log.info("Too many lookups waiting; skipped %s.", request.account_id)
            return False
        self.last_lookup[request.account_id] = now
        return True

    async def _listen(self) -> None:
        url = URL(self.settings.server_url) / "api/v1/commands/stream"
        headers = {
            "Authorization": f"Bearer {self.settings.token}",
            "Accept": "text/event-stream",
        }
        async with self.session.get(
            url, headers=headers, timeout=STREAM_TIMEOUT
        ) as response:
            if response.status != HTTP_OK:
                text = (await response.text())[:200]
                msg = f"HTTP {response.status}: {text}"
                raise StreamError(msg)
            self.failures = 0
            self.connected = True
            self.status = f"{time.strftime('%H:%M:%S')}: listening for lookups."
            self.log.info("Listening for seenbook lookups.")
            parser = SseParser()
            async for raw in response.content:
                message = parser.feed(raw.decode("utf-8", "replace").rstrip("\r\n"))
                if message is not None and message[0] == "command":
                    request = parse_command(message[1])
                    if request is not None:
                        self.accept(request, now_ms())

    async def _connect_loop(self) -> None:
        while True:
            try:
                await self._listen()
                why = "The server closed the command stream."
            except (StreamError, aiohttp.ClientError, TimeoutError) as e:
                why = f"The command stream failed: {e or type(e).__name__}"
            except (
                Exception
            ) as e:  # never let the stream take the cog down; just reconnect
                self.log.exception("The command stream broke.")
                why = f"The command stream broke: {type(e).__name__}"
            self.connected = False
            delay = backoff(self.failures)
            self.failures += 1
            self.status = f"{time.strftime('%H:%M:%S')}: {why} Reconnecting in {round(delay)} seconds."
            self.log.info("%s Reconnecting in %ds.", why, round(delay))
            await asyncio.sleep(delay)

    async def _work(self) -> None:
        while True:
            request = await self.pending.get()
            try:
                await self.lookup(request)
            except Exception:  # one failed lookup must not stop the others
                self.log.exception("Looking up %s failed.", request.account_id)
            await asyncio.sleep(self.spacing)
