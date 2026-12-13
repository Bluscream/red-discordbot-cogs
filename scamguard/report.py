"""Moderator-facing messages: detection notices and ban reports."""

import contextlib
import io

import discord

from .audit import truncate
from .scoring import Tier, Verdict

COLOURS = {
    Tier.WATCH: discord.Colour.light_grey(),
    Tier.SUSPECT: discord.Colour.gold(),
    Tier.SCAM: discord.Colour.orange(),
    Tier.CERTAIN: discord.Colour.red(),
}
NO_PINGS = discord.AllowedMentions.none()


def detection_embed(
    message: discord.Message,
    verdict: Verdict,
    mode: str,
    outcome: str,
    notes: list[str],
) -> discord.Embed:
    """Summary of one detection. Shows evidence, never the full message."""
    embed = discord.Embed(
        title=f"ScamGuard: {verdict.tier.name.title()} ({verdict.score:.0f})",
        colour=COLOURS.get(verdict.tier, discord.Colour.default()),
        description=f"{message.author.mention} (`{message.author.id}`) in {message.channel.mention}"  # type: ignore[union-attr]
        f"\n[Jump to message]({message.jump_url})",
    )
    embed.add_field(
        name="Scores",
        value=f"text {verdict.text:.0f} · hash {verdict.hash:.0f} · ocr {verdict.ocr:.0f} · "
        f"behaviour {verdict.gate:.0f}",
        inline=False,
    )
    if verdict.evidence:
        lines = [truncate(str(e), 150) for e in verdict.evidence[:8]]
        embed.add_field(name="Evidence", value="\n".join(lines)[:1024], inline=False)
    flags = [
        f
        for f, on in (
            ("demoted", verdict.demoted),
            ("heat escalated", verdict.escalated),
        )
        if on
    ]
    embed.add_field(name="Mode", value=mode)
    embed.add_field(name="Outcome", value=outcome.replace("_", " "))
    if flags or notes:
        embed.add_field(
            name="Notes", value="; ".join(flags + notes)[:1024], inline=False
        )
    return embed


async def post_ban_report(
    channel: discord.TextChannel,
    user: discord.User | discord.Member,
    images: list[tuple[str, bytes]],
    label: str,
    emoji: str,
) -> discord.Message | None:
    """Post a banned member's captured images with the learn reaction."""
    limit = channel.guild.filesize_limit
    files: list[discord.File] = []
    total = 0
    for i, (name, data) in enumerate(images):
        if total + len(data) > limit:
            break
        total += len(data)
        safe = (
            "".join(c for c in name if c.isalnum() or c in "._-")[-60:] or "image.png"
        )
        files.append(discord.File(io.BytesIO(data), filename=f"SPOILER_{i}_{safe}"))
    text = (
        f"**{label}:** {user.mention} (`{user.id}`, {discord.utils.escape_markdown(str(user))})\n"
        f"{len(files)} captured image(s). A moderator can react with {emoji} to teach them to "
        "ScamGuard; removing the reaction undoes it."
    )
    try:
        posted = await channel.send(text, files=files, allowed_mentions=NO_PINGS)
    except discord.HTTPException:
        return None
    with contextlib.suppress(discord.HTTPException):
        await posted.add_reaction(emoji)
    return posted
