"""``[p]scamguard`` group: status and settings. Moderation tools live in :mod:`.tools`."""

from collections.abc import Callable
from itertools import pairwise
from typing import Any, Literal, TypeVar, cast

import discord
from discord import app_commands
from redbot.core import commands
from redbot.core.utils.chat_formatting import box, humanize_list

from . import ocr
from .bans import ScamGuardEvents
from .report import NO_PINGS
from .scoring import Mode

F = TypeVar("F", bound=Callable[..., Any])
TIER_KEYS = ("watch", "suspect", "scam", "certain")
MIN_BAN_SCORE = 78


def check_tiers(tiers: dict[str, int]) -> bool:
    """Whether the tier cut-offs strictly increase."""
    values = [tiers[k] for k in TIER_KEYS]
    return all(a < b for a, b in pairwise(values))


# Every subcommand repeats its permission check: on the slash path discord.py only runs the
# invoked command's own checks, never its parent group's.
def mod() -> Callable[[F], F]:
    """Moderator or Ban Members."""
    return cast("Callable[[F], F]", commands.mod_or_permissions(ban_members=True))


def admin() -> Callable[[F], F]:
    """Admin or Manage Server."""
    return cast("Callable[[F], F]", commands.admin_or_permissions(manage_guild=True))


class ScamGuardCommands(ScamGuardEvents):
    """Status and settings commands."""

    @commands.hybrid_group(name="scamguard", aliases=["sg"], fallback="status")
    @app_commands.default_permissions(ban_members=True)
    @app_commands.guild_only()
    @commands.guild_only()
    @commands.mod_or_permissions(ban_members=True)
    async def scamguard(self, ctx: commands.GuildContext) -> None:
        """Show ScamGuard settings, permissions and counters."""
        s = await self.config.guild(ctx.guild).all()
        me = ctx.guild.me.guild_permissions
        limiter = await self.limiter(ctx.guild)

        def ch(cid: int | None) -> str:
            return f"<#{cid}>" if cid else "not set"

        counters = ", ".join(f"{k} {v}" for k, v in self.counters.items())
        lines = [
            f"Enabled: {s['enabled']}  Mode: {s['mode']}",
            f"Ban score: {s['ban_score']}  Ban hours: {s['ban_hours']}",
            "Tiers: " + ", ".join(f"{k} {s['tiers'][k]}" for k in TIER_KEYS),
            f"Log channel: {ch(s['log_channel'])}  Report channel: {ch(s['report_channel'])} {s['report_emoji']}",
            f"Exempt roles: {len(s['exempt_roles'])}  Exempt channels: {len(s['exempt_channels'])}",
            f"Learned images: {len(self.store(ctx.guild.id).entries)}  Pending unbans: {len(s['timed_bans'])}",
            f"Blocklist: {len(self.blocklist)} domains",
            f"OCR: {'on' if s['ocr'] else 'off'} ({'pytesseract found' if ocr.available() else 'pytesseract missing'})",
            f"Queue: {self.queue.qsize()}/{self.queue.maxsize}  {counters}",
            f"Circuit breaker: {limiter.tripped or 'ok'}",
            f"Bot permissions: ban {me.ban_members}, kick {me.kick_members}, manage messages {me.manage_messages}, timeout {me.moderate_members}",
        ]
        if s["mode"] == Mode.HASHONLY and not (
            s["log_channel"] and s["report_channel"]
        ):
            lines.append(
                "Nothing is enforced until both the log and report channels are set."
            )
        await ctx.send(box("\n".join(lines)))

    @scamguard.command(name="mode")
    @admin()
    async def sg_mode(
        self, ctx: commands.GuildContext, mode: Literal["shadow", "hashonly", "full"]
    ) -> None:
        """Set enforcement: shadow (report only), hashonly (default) or full (not recommended)."""
        await self.config.guild(ctx.guild).mode.set(Mode(mode).value)
        note = (
            " Full also acts on unvalidated text and link scores."
            if mode == "full"
            else ""
        )
        await ctx.send(f"Mode set to **{mode}**.{note}")

    @scamguard.command(name="enabled")
    @admin()
    async def sg_enabled(
        self,
        ctx: commands.GuildContext,
        enabled: bool,  # noqa: FBT001 - Red converts the positional argument
    ) -> None:
        """Turn scanning on or off for this server."""
        await self.config.guild(ctx.guild).enabled.set(enabled)
        await ctx.send(f"ScamGuard is now {'on' if enabled else 'off'}.")

    @scamguard.command(name="threshold")
    @admin()
    async def sg_threshold(
        self,
        ctx: commands.GuildContext,
        name: Literal["banscore", "banhours", "watch", "suspect", "scam", "certain"],
        value: commands.Range[int, 1, 100],
    ) -> None:
        """Set the hash ban score (78 to 100), ban hours, or a tier cut-off."""
        conf = self.config.guild(ctx.guild)
        if name == "banscore":
            if value < MIN_BAN_SCORE:
                await ctx.send(
                    "The ban score cannot go below 78; lower bands are corroboration only."
                )
                return
            await conf.ban_score.set(value)
            await ctx.send(f"Hash ban score set to {value}.")
            return
        if name == "banhours":
            await conf.ban_hours.set(value)
            await ctx.send(f"Temporary bans now last {value} hours.")
            return
        tiers = {**await conf.tiers(), name: value}
        if not check_tiers(tiers):
            await ctx.send("Tiers must increase: watch < suspect < scam < certain.")
            return
        await conf.tiers.set(tiers)
        await ctx.send(f"Tier {name} set to {value}.")

    @scamguard.command(name="logchannel")
    @admin()
    async def sg_logchannel(
        self, ctx: commands.GuildContext, channel: discord.TextChannel | None = None
    ) -> None:
        """Set or clear the moderator log channel."""
        await self.config.guild(ctx.guild).log_channel.set(
            channel.id if channel else None
        )
        await ctx.send(
            f"Log channel {'set to ' + channel.mention if channel else 'cleared'}."
        )

    @scamguard.command(name="reportchannel")
    @admin()
    async def sg_reportchannel(
        self,
        ctx: commands.GuildContext,
        channel: discord.TextChannel | None = None,
        emoji: str | None = None,
    ) -> None:
        """Set or clear the ban report channel, and optionally the learn emoji."""
        await self.config.guild(ctx.guild).report_channel.set(
            channel.id if channel else None
        )
        if emoji:
            await self.config.guild(ctx.guild).report_emoji.set(emoji)
        await ctx.send(
            f"Report channel {'set to ' + channel.mention if channel else 'cleared'}."
        )

    @scamguard.group(name="exempt", fallback="list")
    @admin()
    async def sg_exempt(self, ctx: commands.GuildContext) -> None:
        """List exempt roles and channels."""
        s = await self.config.guild(ctx.guild).all()
        roles = humanize_list([f"<@&{r}>" for r in s["exempt_roles"]]) or "none"
        chans = humanize_list([f"<#{c}>" for c in s["exempt_channels"]]) or "none"
        await ctx.send(
            f"Exempt roles: {roles}\nExempt channels: {chans}",
            allowed_mentions=NO_PINGS,
        )

    @sg_exempt.command(name="role")
    @admin()
    async def exempt_role(self, ctx: commands.GuildContext, role: discord.Role) -> None:
        """Toggle an exempt role."""
        await self._toggle(ctx, "exempt_roles", role.id, role.mention)

    @sg_exempt.command(name="channel")
    @admin()
    async def exempt_channel(
        self, ctx: commands.GuildContext, channel: discord.TextChannel
    ) -> None:
        """Toggle an exempt channel (its threads are exempt too)."""
        await self._toggle(ctx, "exempt_channels", channel.id, channel.mention)

    async def _toggle(
        self, ctx: commands.GuildContext, key: str, item: int, mention: str
    ) -> None:
        async with self.config.guild(ctx.guild).get_attr(key)() as ids:
            added = item not in ids
            if added:
                ids.append(item)
            else:
                ids.remove(item)
        await ctx.send(
            f"{mention} is {'now' if added else 'no longer'} exempt.",
            allowed_mentions=NO_PINGS,
        )

    @scamguard.command(name="invite")
    @admin()
    async def sg_invite(self, ctx: commands.GuildContext, url: str = "") -> None:
        """Set the rejoin invite used in the DM (empty to clear)."""
        await self.config.guild(ctx.guild).invite.set(url)
        await ctx.send("Invite saved." if url else "Invite cleared.")

    @scamguard.command(name="ocr")
    @admin()
    async def sg_ocr(
        self,
        ctx: commands.GuildContext,
        enabled: bool,  # noqa: FBT001 - Red converts the positional argument
    ) -> None:
        """Turn observational OCR on or off (needs pytesseract and tesseract installed)."""
        await self.config.guild(ctx.guild).ocr.set(enabled)
        missing = (
            ""
            if ocr.available()
            else " pytesseract is not installed, so nothing will run."
        )
        await ctx.send(
            f"OCR {'on' if enabled else 'off'}. It is logged only and never raises a verdict."
            + missing
        )

    @scamguard.command(name="untrip")
    @admin()
    async def sg_untrip(self, ctx: commands.GuildContext) -> None:
        """Reset the circuit breaker. The mode stays shadow until you change it."""
        async with self._config_lock:
            await self.config.guild(ctx.guild).limiter.set({})
        await ctx.send("Circuit breaker reset. Set the mode again when you are ready.")
