"""Turn a verdict into Discord actions, recording an explicit outcome reason for the audit."""

import datetime as dt
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import discord

from .limits import ActionLimiter, IncidentDedupe
from .scoring import Mode, Tier, Verdict

MAX_MESSAGE_AGE = dt.timedelta(minutes=5)
TIMEOUT = dt.timedelta(minutes=60)
BAN_PRUNE_SECONDS = 3600
BAN_REASON_PREFIX = "ScamGuard:"

Schedule = Callable[[float | None], Awaitable[None]]


@dataclass(slots=True)
class Outcome:
    """What enforcement did (or why it did not)."""

    reason: str
    description: str
    acted: bool = False
    ops: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _render(template: str, guild: discord.Guild, hours: int, invite: str) -> str:
    return (
        template.replace("{guild}", guild.name)
        .replace("{hours}", str(hours))
        .replace("{invite}", invite or "(ask a moderator for an invite)")
    )


async def _dm(member: discord.Member, body: str, out: Outcome) -> None:
    out.ops.append("dm")
    try:
        await member.send(body)
        out.notes.append("DM delivered")
    except discord.HTTPException:
        out.notes.append("DM not delivered")


def _can_act(member: discord.Member, perm: str) -> bool:
    me = member.guild.me
    return bool(getattr(me.guild_permissions, perm)) and me.top_role > member.top_role


def channels_ready(guild: discord.Guild, settings: dict[str, Any]) -> bool:
    """Whether the log and report channels exist and the bot can post (with files) there."""
    for key, need_files in (("log_channel", False), ("report_channel", True)):
        channel = guild.get_channel(settings[key] or 0)
        if not isinstance(channel, discord.TextChannel):
            return False
        perms = channel.permissions_for(guild.me)
        if not (perms.send_messages and (perms.attach_files or not need_files)):
            return False
    return True


def _stale(message: discord.Message) -> bool:
    return discord.utils.utcnow() - message.created_at > MAX_MESSAGE_AGE


async def hash_ban(
    message: discord.Message,
    member: discord.Member,
    verdict: Verdict,
    settings: dict[str, Any],
    limiter: ActionLimiter,
    dedupe: IncidentDedupe,
    schedule: Schedule,
) -> Outcome:
    """HashOnly: temporarily ban on a confident moderator-taught image match, nothing else.

    ``schedule(expiry)`` persists the unban time before the ban and ``schedule(None)`` undoes
    it if the ban fails, so a crash between the two can never leave a permanent ban.
    """
    hours = int(settings["ban_hours"])
    out = Outcome("none", f"temporary ban {hours}h (learned image hash)")
    guild = member.guild
    if verdict.hash < settings["ban_score"]:
        out.reason, out.description = (
            "below_threshold",
            "log only (no learned image match)",
        )
        return out
    if not channels_ready(guild, settings):
        out.reason = "not_configured"
        out.notes.append("refused: log and report channels must exist and be postable")
        return out
    if _stale(message):
        out.reason = "stale"
        return out
    key = (guild.id, member.id)
    if not dedupe.admit(key):
        out.reason = "deduplicated"
        return out
    if not _can_act(member, "ban_members"):
        dedupe.release(key)
        out.reason = "missing_permission"
        return out
    if refusal := limiter.try_take("ban"):
        dedupe.release(key)
        out.reason = "rate_limited"
        out.notes.append(refusal)
        return out
    await _dm(
        member, _render(settings["hash_dm"], guild, hours, settings["invite"]), out
    )
    await schedule(discord.utils.utcnow().timestamp() + hours * 3600)
    out.ops.append("ban")
    try:
        await guild.ban(
            member,
            reason=f"{BAN_REASON_PREFIX} learned image hash match; temporary {hours}h ban",
            delete_message_seconds=BAN_PRUNE_SECONDS,
        )
    except discord.HTTPException as e:
        await schedule(None)
        dedupe.release(key)
        if isinstance(e, discord.Forbidden):
            out.reason = "missing_permission"
        else:
            out.reason = "ban_failed"
            out.notes.append(f"ban failed: HTTP {e.status}")
        return out
    out.reason, out.acted = "ban_succeeded", True
    return out


async def _run(kind: str, message: discord.Message, member: discord.Member) -> None:
    if kind == "delete":
        await message.delete()
    elif kind == "timeout":
        await member.timeout(TIMEOUT, reason=f"{BAN_REASON_PREFIX} scam content")
    else:
        await member.kick(
            reason=f"{BAN_REASON_PREFIX} scam content (likely compromised)"
        )


async def full(
    message: discord.Message,
    member: discord.Member,
    verdict: Verdict,
    settings: dict[str, Any],
    limiter: ActionLimiter,
    dedupe: IncidentDedupe,
) -> Outcome:
    """Full: delete at Suspect, plus timeout at Scam, plus DM and kick at Certain.

    The penalty (timeout or kick) is one incident per member per hour, and its permission and
    rate limit are checked before the DM so nobody is told about a kick that cannot happen.
    """
    penalty = {
        Tier.SCAM: ("timeout", "moderate_members"),
        Tier.CERTAIN: ("kick", "kick_members"),
    }
    out = Outcome(
        "none", {Tier.SUSPECT: "delete", Tier.SCAM: "delete + timeout 60m",
                 Tier.CERTAIN: "DM + delete + kick"}.get(verdict.tier, "log only"),
    )  # fmt: skip
    if verdict.tier <= Tier.WATCH:
        out.reason = "below_threshold"
        return out
    if not settings["log_channel"]:
        out.reason = "not_configured"
        return out
    if _stale(message):
        out.reason = "stale"
        return out
    steps = ["delete"]
    reasons: list[str] = []
    if verdict.tier in penalty:
        kind, perm = penalty[verdict.tier]
        key = (member.guild.id, member.id)
        if not _can_act(member, perm):
            reasons.append("missing_permission")
        elif not dedupe.admit(key):
            reasons.append("deduplicated")
        elif refusal := limiter.try_take(kind):
            dedupe.release(key)
            reasons.append("rate_limited")
            out.notes.append(refusal)
        else:
            steps.append(kind)
            if kind == "kick":
                body = _render(
                    settings["appeal_dm"], member.guild, 0, settings["invite"]
                )
                await _dm(member, body, out)
    if refusal := limiter.try_take("delete"):
        steps.remove("delete")
        reasons.append("rate_limited")
        out.notes.append(refusal)
    for kind in steps:
        out.ops.append(kind)
        try:
            await _run(kind, message, member)
            out.acted = True
        except discord.Forbidden:
            reasons.append("missing_permission")
        except discord.HTTPException as e:
            reasons.append("action_failed")
            out.notes.append(f"{kind} failed: HTTP {e.status}")
    out.reason = (
        "action_succeeded"
        if out.acted
        else (reasons[0] if reasons else "action_failed")
    )
    out.notes += [r.replace("_", " ") for r in reasons if out.acted]
    return out


async def apply(
    message: discord.Message,
    member: discord.Member,
    verdict: Verdict,
    settings: dict[str, Any],
    limiter: ActionLimiter,
    dedupe: IncidentDedupe,
    schedule: Schedule,
) -> Outcome:
    """Dispatch on the guild's mode."""
    mode = Mode(settings["mode"])
    if mode is Mode.HASHONLY:
        return await hash_ban(
            message, member, verdict, settings, limiter, dedupe, schedule
        )
    if mode is Mode.FULL:
        return await full(message, member, verdict, settings, limiter, dedupe)
    return Outcome("shadow", "report only (shadow mode)")
