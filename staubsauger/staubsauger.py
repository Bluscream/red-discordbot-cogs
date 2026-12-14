"""Staubsauger: reports the people this bot sees to a self-hosted seenbook server."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any, ClassVar

import aiohttp
import discord
from redbot.core import Config, commands

from . import events
from .lookups import LookupRequest, Lookups
from .seenbook import (
    Event,
    EventQueue,
    Observer,
    PostResult,
    Settings,
    Throttle,
    now_ms,
    post_events,
)

if TYPE_CHECKING:
    from redbot.core.bot import Red

log = logging.getLogger("red.blu.staubsauger")

SERVICE = "seenbook"
PLATFORM = "discord"
PERSIST_SECONDS = 30
BACKFILL_PAUSE = 0.05


class Staubsauger(commands.Cog):
    """Report the people this bot sees to a self-hosted seenbook server.

    Two member limits apply. The active limit covers anything that makes extra requests to Discord
    (backfill and member chunking). The passive limit covers events the bot already receives
    (messages, member, voice and presence events). Allowlisted guilds ignore both.
    """

    default_global_settings: ClassVar[dict[str, Any]] = {
        "active_member_limit": 5000,
        "passive_member_limit": 1_000_000,
        "allowlist": [],
        "flush_seconds": 10,
        "lookups": True,
        "queue": [],
    }

    def __init__(self, bot: Red) -> None:
        self.bot = bot
        self.config = Config.get_conf(
            self, identifier=0x5EE4B00C, force_registration=True
        )
        self.config.register_global(**self.default_global_settings)
        self.session = aiohttp.ClientSession()
        self.queue = EventQueue(post=self._post, log=log)
        self.throttle = Throttle()
        self.lookups = Lookups(
            session=self.session, log=log, platform=PLATFORM, lookup=self._lookup
        )
        self.passive_limit = 1_000_000
        self.allowlist: set[int] = set()
        self.self_id = 0
        self._persist_task: asyncio.Task[None] | None = None

    async def red_delete_data_for_user(self, **_kwargs: object) -> None:
        """Nothing is stored per user beyond the transient send queue."""

    async def _post(
        self, settings: Settings, observer: Observer, batch: list[Event]
    ) -> PostResult:
        return await post_events(
            self.session, settings.server_url, settings.token, observer, batch
        )

    async def cog_load(self) -> None:
        """Restore the saved queue and start sending."""
        self.queue.restore(await self.config.queue())
        await self._reload_settings()
        self._persist_task = asyncio.create_task(self._persist_loop())
        self.queue.start()

    async def cog_unload(self) -> None:
        """Stop sending and save what is left."""
        self.queue.stop()
        self.lookups.stop()
        if self._persist_task is not None:
            self._persist_task.cancel()
        await self._persist()
        await self.session.close()

    async def _persist(self) -> None:
        if self.queue.dirty:
            self.queue.dirty = False
            await self.config.queue.set(self.queue.snapshot())

    async def _persist_loop(self) -> None:
        while True:
            await asyncio.sleep(PERSIST_SECONDS)
            try:
                await self._persist()
            except Exception:  # keep the loop alive; the next round retries
                log.exception("Saving the queue failed.")

    async def _reload_settings(self) -> None:
        tokens = await self.bot.get_shared_api_tokens(SERVICE)
        settings = await self.config.all()
        self.passive_limit = int(settings["passive_member_limit"])
        self.allowlist = {int(g) for g in settings["allowlist"]}
        self.queue.reconfigure(
            Settings(
                tokens.get("url", ""),
                tokens.get("token", ""),
                float(settings["flush_seconds"]),
            )
        )
        self.lookups.configure(self.queue.settings, enabled=bool(settings["lookups"]))
        if not self.queue.settings.ready:
            log.info(
                "No seenbook url/token set; collecting nothing until `staubsauger set` is used."
            )

    @property
    def active(self) -> bool:
        """Whether events should be collected: configured and logged in."""
        if not self.queue.settings.ready or self.bot.user is None:
            return False
        if self.queue.observer is None:
            self.self_id = self.bot.user.id
            self.queue.observer = {
                "accountId": str(self.self_id),
                "accountName": self.bot.user.name,
            }
        return True

    def passive_ok(self, guild: discord.Guild | None) -> bool:
        """Whether events the bot already receives from this guild are reported."""
        return (
            guild is None
            or guild.id in self.allowlist
            or (guild.member_count or 0) <= self.passive_limit
        )

    def _seen_membership(self, member: discord.Member, at: int) -> None:
        if self.throttle.due(f"mb:{member.guild.id}:{member.id}", at):
            self.queue.enqueue(events.member_event(member, at))

    @commands.Cog.listener()
    async def on_red_api_tokens_update(
        self, service_name: str, _api_tokens: dict[str, str]
    ) -> None:
        """Pick up a changed url or token."""
        if service_name == SERVICE:
            await self._reload_settings()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Report the author, and their membership at most every 10 minutes."""
        if (
            not self.active
            or message.webhook_id is not None
            or message.author.id == self.self_id
            or not self.passive_ok(message.guild)
        ):
            return
        at = events.millis(message.created_at) or now_ms()
        self.queue.enqueue(
            events.message_seen(
                message.id, message.author, message.channel, message.guild, at
            )
        )
        if isinstance(message.author, discord.Member):
            self._seen_membership(message.author, at)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """Report a new membership."""
        if self.active and self.passive_ok(member.guild):
            at = now_ms()
            self.throttle.due(f"mb:{member.guild.id}:{member.id}", at)
            self.queue.enqueue(events.member_event(member, at))

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        """Report a member leaving, also when they were not cached."""
        guild = self.bot.get_guild(payload.guild_id)
        if self.active and guild is not None and self.passive_ok(guild):
            self.queue.enqueue(events.left_event(guild, payload.user, now_ms()))

    @commands.Cog.listener()
    async def on_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        """Report nick, role and boost changes."""
        if (
            self.active
            and self.passive_ok(after.guild)
            and events.member_changed(before, after)
        ):
            at = now_ms()
            self.throttle.due(f"mb:{after.guild.id}:{after.id}", at)
            self.queue.enqueue(events.member_event(after, at))

    @commands.Cog.listener()
    async def on_user_update(self, _before: discord.User, after: discord.User) -> None:
        """Report name and avatar changes."""
        if self.active:
            self.queue.enqueue(events.user_seen(after, now_ms()))

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Report voice joins and leaves; a move is a leave plus a join."""
        if self.active and self.passive_ok(member.guild):
            self.queue.extend(
                events.voice_events(
                    member, before.channel, after.channel, member.guild, now_ms()
                )
            )

    @commands.Cog.listener()
    async def on_presence_update(
        self, _before: discord.Member, after: discord.Member
    ) -> None:
        """Report status and activity, throttled per user."""
        # Only fires with the presences intent; without it this listener simply never runs.
        if not self.active or not self.passive_ok(after.guild):
            return
        status = str(after.status)
        at = now_ms()
        # A change makes a new key and goes out at once; the copies from every shared guild collapse.
        if self.throttle.due(
            f"p:{after.id}:{status}:{events.activity_text(after.activities)}", at
        ):
            self.queue.enqueue(
                events.presence_seen(after, status, after.activities, at)
            )

    async def _lookup(self, request: LookupRequest) -> None:
        """Answer a lookup from seenbook: fetch the user and send what the bot can see of them."""
        if not self.active or not request.account_id.isdigit():
            return
        user_id = int(request.account_id)
        try:
            user = await self.bot.fetch_user(user_id)
        except discord.NotFound:
            log.info("Lookup: Discord has no user %s.", user_id)
            return
        except discord.HTTPException as e:
            log.info("Lookup of %s failed: %s", user_id, e)
            return
        members = [m for g in self.bot.guilds if (m := g.get_member(user_id))]
        log.info(
            "Lookup of %s (%s): %d shared guilds in the cache.",
            user_id,
            user.name,
            len(members),
        )
        self.queue.extend(
            events.lookup_events(
                user, members, now_ms(), presences=self.bot.intents.presences
            )
        )
        await self.queue.flush()

    async def backfill(self, guild: discord.Guild) -> str:
        """Queue a guild's member list. Fetching it counts against the active limit."""
        limit = int(await self.config.active_member_limit())
        allowed = guild.id in self.allowlist
        if not guild.chunked:
            if not allowed and (guild.member_count or 0) > limit:
                return f"{guild.name} has {guild.member_count} members, more than the active limit of {limit}. Allowlist it to fetch it anyway."
            if not self.bot.intents.members:
                return (
                    "The members intent is off, so the member list cannot be fetched."
                )
            await guild.chunk()
        elif not self.passive_ok(guild):
            return f"{guild.name} is over the passive limit of {self.passive_limit} members."
        at = now_ms()
        for index, member in enumerate(guild.members):
            self.queue.enqueue(events.crawl_seen(member, at))
            self.queue.enqueue(events.member_event(member, at, "bf"))
            if index % 500 == 0:
                await asyncio.sleep(BACKFILL_PAUSE)
        return f"Queued {len(guild.members)} members of {guild.name}."

    @commands.group()
    @commands.is_owner()
    async def staubsauger(self, ctx: commands.Context) -> None:
        """Report the people this bot sees to seenbook."""

    @staubsauger.group(name="set")
    async def staubsauger_set(self, ctx: commands.Context) -> None:
        """Change the server, token and limits."""

    @staubsauger_set.command(name="url")
    async def set_url(self, ctx: commands.Context, url: str) -> None:
        """Set the seenbook server address, e.g. http://192.168.2.11:8787."""
        await self.bot.set_shared_api_tokens(SERVICE, url=url.rstrip("/"))
        await ctx.send("The server address is saved.")

    @staubsauger_set.command(name="token")
    async def set_token(self, ctx: commands.Context, token: str) -> None:
        """Set the client token. Use this in DMs; in a server the message is deleted."""
        if ctx.guild is not None:
            with contextlib.suppress(discord.HTTPException):
                await ctx.message.delete()
        await self.bot.set_shared_api_tokens(SERVICE, token=token)
        await ctx.send("The token is saved.")

    @staubsauger_set.command(name="activelimit")
    async def set_active_limit(self, ctx: commands.Context, members: int) -> None:
        """Largest guild that backfill may fetch from Discord."""
        await self.config.active_member_limit.set(max(0, members))
        await ctx.send(f"Backfill now fetches guilds up to {members} members.")

    @staubsauger_set.command(name="passivelimit")
    async def set_passive_limit(self, ctx: commands.Context, members: int) -> None:
        """Largest guild whose received events are reported."""
        await self.config.passive_member_limit.set(max(0, members))
        await self._reload_settings()
        await ctx.send(f"Events from guilds up to {members} members are reported.")

    @staubsauger_set.command(name="lookups")
    async def set_lookups(self, ctx: commands.Context, *, enabled: bool) -> None:
        """Answer seenbook's lookups when someone opens a person's page (on by default)."""
        await self.config.lookups.set(enabled)
        await self._reload_settings()
        await ctx.send(f"Lookups are {'on' if enabled else 'off'}.")

    @staubsauger.command(name="allow")
    async def allow(self, ctx: commands.Context, guild_id: int) -> None:
        """Toggle a guild on the allowlist, which ignores both member limits."""
        async with self.config.allowlist() as allowlist:
            if guild_id in allowlist:
                allowlist.remove(guild_id)
                verb = "removed from"
            else:
                allowlist.append(guild_id)
                verb = "added to"
        await self._reload_settings()
        await ctx.send(f"Guild {guild_id} was {verb} the allowlist.")

    @staubsauger.command(name="status")
    async def status(self, ctx: commands.Context) -> None:
        """Show the queue and the last result."""
        s = self.queue.stats
        intents = self.bot.intents
        await ctx.send(
            f"Server: {self.queue.settings.server_url or 'not set'}, token {'set' if self.queue.settings.token else 'not set'}\n"
            f"Queued {len(self.queue)}, sent {s.sent}, duplicates {s.duplicates}, rejected {s.rejected}, dropped {s.dropped}\n"
            f"Intents: members {intents.members}, presences {intents.presences}\n{s.status}\n"
            f"Lookups: {self.lookups.status}"
        )

    @staubsauger.command(name="backfill")
    async def backfill_command(
        self, ctx: commands.Context, guild: discord.Guild | None = None
    ) -> None:
        """Queue the member list of a guild, the current one by default."""
        target = guild or ctx.guild
        if target is None:
            await ctx.send("Name a guild by id when using this in DMs.")
            return
        if not self.active:
            await ctx.send("Set the url and token first.")
            return
        async with ctx.typing():
            await ctx.send(await self.backfill(target))

    @staubsauger.command(name="flush")
    async def flush(self, ctx: commands.Context) -> None:
        """Send everything queued now."""
        if not self.active:
            await ctx.send("Set the url and token first.")
            return
        await self.queue.flush(manual=True)
        await self._persist()
        await ctx.send(
            f"{len(self.queue)} events still queued. {self.queue.stats.status}"
        )
