"""Moderation subcommands (pardon, stats, test, hash, feeds) and the final cog class."""

import asyncio
import time

import discord
from redbot.core import commands
from redbot.core.utils.chat_formatting import box, pagify

from .commands import ScamGuardCommands, mod
from .core import Job
from .gate import GateResult
from .scan import is_image, learn


class ScamGuard(ScamGuardCommands):
    """Image-aware scam detection: moderator-taught image hashes, text and link scoring.

    HashOnly (the default) temporarily bans only re-posts of images a moderator has taught.
    """

    __author__ = "Bluscream"
    __version__ = "1.0.0"

    def format_help_for_context(self, ctx: commands.Context) -> str:
        """Show the cog version in help."""
        return f"{super().format_help_for_context(ctx)}\n\nVersion: {self.__version__}"

    async def _pop_schedule(self, guild: discord.Guild, user_id: int) -> None:
        async with self._config_lock, self.config.guild(guild).timed_bans() as bans:
            bans.pop(str(user_id), None)

    @ScamGuardCommands.scamguard.command(name="pardon")
    @mod()
    async def sg_pardon(self, ctx: commands.GuildContext, user: discord.User) -> None:
        """Lift a ScamGuard temporary ban early."""
        if str(user.id) not in await self.config.guild(ctx.guild).timed_bans():
            await ctx.send(
                "That user has no ScamGuard ban. Use Discord to unban other bans."
            )
            return
        try:
            await ctx.guild.unban(user, reason=f"ScamGuard: pardon by {ctx.author}")
        except discord.NotFound:
            pass
        except discord.HTTPException:
            await ctx.send("Could not unban that user; the scheduled unban stays.")
            return
        await self._pop_schedule(ctx.guild, user.id)
        await ctx.send("Unbanned.")

    @ScamGuardCommands.scamguard.command(name="keepbanned")
    @mod()
    async def sg_keepbanned(
        self, ctx: commands.GuildContext, user: discord.User
    ) -> None:
        """Cancel the automatic unban so a ScamGuard ban becomes permanent."""
        if str(user.id) not in await self.config.guild(ctx.guild).timed_bans():
            await ctx.send("That user has no pending ScamGuard unban.")
            return
        await self._pop_schedule(ctx.guild, user.id)
        await ctx.send("The ban will no longer be lifted automatically.")

    @ScamGuardCommands.scamguard.command(name="stats")
    @mod()
    async def sg_stats(
        self, ctx: commands.GuildContext, hours: commands.Range[int, 1, 720] = 24
    ) -> None:
        """Summarise detections and outcomes from the audit log."""
        loop = asyncio.get_running_loop()
        records = await loop.run_in_executor(
            None, self.audit.recent, hours * 3600, ctx.guild.id
        )
        if not records:
            await ctx.send(f"No detections in the last {hours} hours.")
            return
        by: dict[str, int] = {}
        for r in records:
            key = f"{r.get('tier')} / {r.get('outcomeReason')}"
            by[key] = by.get(key, 0) + 1
        users = len({r.get("user") for r in records})
        body = "\n".join(f"{k}: {v}" for k, v in sorted(by.items()))
        await ctx.send(
            box(f"{len(records)} detections, {users} accounts, last {hours}h\n{body}")
        )

    @ScamGuardCommands.scamguard.command(name="test")
    @mod()
    async def sg_test(
        self,
        ctx: commands.GuildContext,
        image: discord.Attachment | None = None,
        *,
        text: str = "",
    ) -> None:
        """Dry-run text and attached images through the detector. Nothing is enforced."""
        own = [] if ctx.interaction else ctx.message.attachments
        atts = [a for a in [*own, *([image] if image else [])] if is_image(a)]
        s = await self.config.guild(ctx.guild).all()
        gate = GateResult(0.0, [], scan_images=bool(atts), run_ocr=bool(atts))
        score = self.scorer.score(text)
        job = Job(ctx.message, ctx.author, s, score, gate, atts, time.monotonic())
        verdict, stats = await self.evaluate_job(job, archive=False)
        lines = [
            f"Tier {verdict.tier.name} score {verdict.score:.0f} (text {verdict.text:.0f}, hash {verdict.hash:.0f})"
        ]
        lines += [str(e) for e in verdict.evidence] or ["no evidence"]
        lines.append(f"images {stats['images']}  matches {stats['hashMatches']}")
        if verdict.demoted:
            lines.append("demoted to watch (normal behaviour or discussion)")
        await ctx.send(box("\n".join(lines)[:1900]))

    @ScamGuardCommands.scamguard.group(name="hash")
    @mod()
    async def sg_hash(self, ctx: commands.GuildContext) -> None:
        """Manage learned scam images."""

    async def _source(
        self, ctx: commands.GuildContext, link: str
    ) -> discord.Message | None:
        """Resolve a message in this server that the invoker can read."""
        try:
            found = await commands.MessageConverter().convert(ctx, link)
        except commands.BadArgument:
            return None
        channel = found.channel
        if found.guild != ctx.guild or not isinstance(
            channel, discord.abc.GuildChannel
        ):
            return None
        perms = channel.permissions_for(ctx.author)
        return found if perms.view_channel and perms.read_message_history else None

    @sg_hash.command(name="add")
    @mod()
    async def hash_add(
        self,
        ctx: commands.GuildContext,
        image: discord.Attachment | None = None,
        message: str = "",
        *,
        label: str = "",
    ) -> None:
        """Teach an attached image, or the images of a message (link or ID) in this server."""
        atts = [image] if image else []
        source = 0
        if message:
            found = await self._source(ctx, message)
            if found is None:
                await ctx.send(
                    "I could not find that message in a channel you can read here."
                )
                return
            atts += found.attachments
            source = found.id
        elif not ctx.interaction:
            atts += ctx.message.attachments
        if not atts:
            await ctx.send("Attach an image or give a message link.")
            return
        store = self.store(ctx.guild.id)
        learned, skipped = await learn(
            store, self.store_lock, atts, ctx.author.id, source, label or "manual"
        )
        await ctx.send(
            f"Learned {learned} image(s), skipped {skipped}. The store holds {len(store.entries)}."
        )

    @sg_hash.command(name="list")
    @mod()
    async def hash_list(self, ctx: commands.GuildContext) -> None:
        """List learned images."""
        entries = sorted(
            self.store(ctx.guild.id).entries, key=lambda e: e.added_at, reverse=True
        )
        if not entries:
            await ctx.send("No learned images yet.")
            return
        rows = [
            f"{e.id} {'on ' if e.enabled else 'off'} hits {e.hits:<4} {time.strftime('%Y-%m-%d', time.gmtime(e.added_at))} {e.label.replace('`', '')}"
            for e in entries
        ]
        for page in pagify("\n".join(rows), page_length=1800):
            await ctx.send(box(page))

    @sg_hash.command(name="remove")
    @mod()
    async def hash_remove(self, ctx: commands.GuildContext, id_or_label: str) -> None:
        """Forget a learned image by ID or label."""
        async with self.store_lock:
            removed = self.store(ctx.guild.id).remove_where(id_or_label=id_or_label)
        await ctx.send(f"Removed {removed} entr{'y' if removed == 1 else 'ies'}.")

    @sg_hash.command(name="enable")
    @mod()
    async def hash_enable(self, ctx: commands.GuildContext, id_or_label: str) -> None:
        """Re-enable a learned image."""
        await self._set_enabled(ctx, id_or_label, enabled=True)

    @sg_hash.command(name="disable")
    @mod()
    async def hash_disable(self, ctx: commands.GuildContext, id_or_label: str) -> None:
        """Disable a learned image without forgetting it."""
        await self._set_enabled(ctx, id_or_label, enabled=False)

    async def _set_enabled(
        self, ctx: commands.GuildContext, key: str, *, enabled: bool
    ) -> None:
        store = self.store(ctx.guild.id)
        async with self.store_lock:
            entry = store.find(key)
            if entry is not None:
                entry.enabled = enabled
                store.save()
        if entry is None:
            await ctx.send("No learned image with that ID or label.")
            return
        await ctx.send(f"{entry.id} {'enabled' if enabled else 'disabled'}.")

    @ScamGuardCommands.scamguard.group(name="feeds", fallback="status")
    @mod()
    async def sg_feeds(self, ctx: commands.GuildContext) -> None:
        """Show the scam-domain blocklist status."""
        when = (
            time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(self.feeds_refreshed))
            if self.feeds_refreshed
            else "not this session"
        )
        rows = [f"{len(self.blocklist)} domains, refreshed {when}"]
        rows += [
            f"{n if n >= 0 else 'failed'}: {u}"
            for u, n in self.blocklist.sources.items()
        ]
        await ctx.send(box("\n".join(rows)))

    @sg_feeds.command(name="refresh")
    @commands.is_owner()
    async def feeds_refresh(self, ctx: commands.GuildContext) -> None:
        """Fetch the blocklist feeds now (bot owner)."""
        async with ctx.typing():
            sources = await self.refresh_feeds()
        await ctx.send(
            box(
                "\n".join(
                    f"{n if n >= 0 else 'failed'}: {u}" for u, n in sources.items()
                )
            )
        )
