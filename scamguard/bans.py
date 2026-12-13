"""Ban reports, banhammer learning, timed unbans and the periodic loops."""

import asyncio
import contextlib
import logging
import time

import discord
from redbot.core import commands

from . import defaults
from .core import WORKERS, ScamGuardBase
from .enforce import BAN_REASON_PREFIX
from .feeds import fetch_feeds
from .report import NO_PINGS, post_ban_report
from .scan import learn

log = logging.getLogger("red.blu.scamguard")

TICK = 60
MAX_BACKOFF = 3600


class ScamGuardEvents(ScamGuardBase):
    """Listeners and loops around bans."""

    async def cog_load(self) -> None:
        """Start the workers and the periodic loops."""
        for _ in range(WORKERS):
            self.spawn(self.worker())
        self.spawn(self._maintenance_loop())
        self.spawn(self._feed_loop())

    async def cog_unload(self) -> None:
        """Stop background tasks and persist pending hit counters."""
        for task in list(self._tasks):
            task.cancel()
        for store in self.stores.values():
            with contextlib.suppress(OSError):
                store.flush()

    async def _active(self, guild: discord.Guild) -> bool:
        if await self.bot.cog_disabled_in_guild(self, guild):
            return False
        return bool(await self.config.guild(guild).enabled())

    @commands.Cog.listener()
    async def on_member_ban(
        self, guild: discord.Guild, user: discord.User | discord.Member
    ) -> None:
        """Post captured images of a banned account ScamGuard had flagged or banned."""
        if not await self._active(guild):
            return
        s = await self.config.guild(guild).all()
        ours = str(user.id) in s["timed_bans"]
        if not (ours or self.archive.is_retained(guild.id, user.id)):
            return
        images = self.archive.images(guild.id, user.id)
        if not (images or s["report_without_images"]):
            return
        expires = s["timed_bans"].get(str(user.id))
        label = (
            f"Banned for {round((expires - time.time()) / 3600)} hours"
            if expires
            else "Banned"
        )
        channel = guild.get_channel(s["report_channel"] or 0)
        posted = None
        if isinstance(channel, discord.TextChannel):
            posted = await post_ban_report(
                channel, user, images, label, s["report_emoji"]
            )
        if posted:
            self.archive.forget(guild.id, user.id)
            return
        fallback = guild.get_channel(s["log_channel"] or 0)
        if isinstance(fallback, discord.TextChannel):
            with contextlib.suppress(discord.HTTPException):
                await fallback.send(
                    f"ScamGuard: {label.lower()} {user.mention} (`{user.id}`), but the ban "
                    "report could not be posted. Check the report channel and my permissions.",
                    allowed_mentions=NO_PINGS,
                )

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User) -> None:
        """Someone lifted the ban by hand: drop our schedule so we never touch it again."""
        async with self._config_lock, self.config.guild(guild).timed_bans() as bans:
            bans.pop(str(user.id), None)
        self.unban_retry.pop((guild.id, user.id), None)

    @commands.Cog.listener()
    async def on_raw_reaction_add(
        self, payload: discord.RawReactionActionEvent
    ) -> None:
        """Banhammer on a ban report teaches its images."""
        await self._reaction(payload, teach=True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(
        self, payload: discord.RawReactionActionEvent
    ) -> None:
        """Unteach what this moderator's banhammer taught when they remove it."""
        await self._reaction(payload, teach=False)

    async def _reaction(
        self, payload: discord.RawReactionActionEvent, *, teach: bool
    ) -> None:
        guild = self.bot.get_guild(payload.guild_id or 0)
        me = self.bot.user
        if guild is None or me is None or payload.user_id == me.id:
            return
        if not await self._active(guild):
            return
        s = await self.config.guild(guild).all()
        if (
            payload.channel_id != s["report_channel"]
            or str(payload.emoji) != s["report_emoji"]
        ):
            return
        member = guild.get_member(payload.user_id)
        if member is None or member.bot:
            return
        if not (await self.bot.is_mod(member) or member.guild_permissions.ban_members):
            return
        channel = guild.get_channel(payload.channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        try:
            message = await channel.fetch_message(payload.message_id)
        except discord.HTTPException:
            return
        if message.author.id != me.id:
            return
        store = self.store(guild.id)
        if teach:
            if any(e.source_message_id == message.id for e in store.entries):
                return
            learned, skipped = await learn(
                store,
                self.store_lock,
                message.attachments,
                member.id,
                message.id,
                "banhammer",
            )
            text = (
                f"Learned **{learned}** image(s) from that report, taught by {member.mention}. "
                "Remove the reaction to undo."
            )
            if skipped:
                text += f" {skipped} skipped (unreadable or too plain)."
        else:
            async with self.store_lock:
                removed = store.remove_where(
                    source_message_id=message.id, added_by=member.id
                )
            if not removed:
                return
            text = f"Unlearned **{removed}** image(s) from that report, undone by {member.mention}."
        with contextlib.suppress(discord.HTTPException):
            await channel.send(text, allowed_mentions=NO_PINGS)

    async def lift(self, guild: discord.Guild, user_id: int) -> bool:
        """Unban if the ban is still ScamGuard's; ``True`` when the schedule can be dropped."""
        try:
            ban = await guild.fetch_ban(discord.Object(user_id))
            if not (ban.reason or "").startswith(BAN_REASON_PREFIX):
                return True
            await guild.unban(
                discord.Object(user_id),
                reason=f"{BAN_REASON_PREFIX} temporary ban expired",
            )
        except discord.NotFound:
            return True
        except discord.HTTPException:
            return False
        return True

    async def _expire_bans(self) -> None:
        now = time.time()
        for guild_id, data in (await self.config.all_guilds()).items():
            due = [u for u, at in data.get("timed_bans", {}).items() if at <= now]
            if not due:
                continue
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                # The bot left this server; its bans are no longer ours to lift.
                await self.config.guild_from_id(guild_id).timed_bans.clear()
                continue
            for user in due:
                key = (guild_id, int(user))
                tries, next_at = self.unban_retry.get(key, (0, 0.0))
                if next_at > now:
                    continue
                if not await self.lift(guild, int(user)):
                    delay = min(MAX_BACKOFF, TICK * 2**tries)
                    self.unban_retry[key] = (tries + 1, now + delay)
                    continue
                self.unban_retry.pop(key, None)
                async with self._config_lock, self.config.guild(
                    guild
                ).timed_bans() as bans:
                    bans.pop(user, None)

    async def _maintenance_loop(self) -> None:
        await self.bot.wait_until_red_ready()
        while True:
            try:
                await self._expire_bans()
                self.activity.sweep()
                self.archive.sweep()
                for store in self.stores.values():
                    store.flush()
            except Exception:
                log.exception("ScamGuard maintenance failed")
            await asyncio.sleep(TICK)

    async def refresh_feeds(self) -> dict[str, int]:
        """Fetch every feed; the old list stays unless all feeds succeed."""
        found, sources = await fetch_feeds()
        if all(n >= 0 for n in sources.values()):
            loop = asyncio.get_running_loop()
            if await loop.run_in_executor(None, self.blocklist.replace, found, sources):
                self.feeds_refreshed = time.time()
        return sources

    async def _feed_loop(self) -> None:
        await self.bot.wait_until_red_ready()
        while True:
            try:
                await self.refresh_feeds()
            except Exception:
                log.exception("ScamGuard feed refresh failed")
            await asyncio.sleep(defaults.BLOCKLIST_REFRESH_HOURS * 3600)
