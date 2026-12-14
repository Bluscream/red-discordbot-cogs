"""Pure mapping from discord.py objects to seenbook events. Mirrors the Equicord Staubsauger plugin."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, Protocol

from discord import ActivityType, ChannelType, Status

from .seenbook import Event, clip

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from datetime import datetime

AVATAR_SIZE = 128
MAX_ROLES = 500

CHANNEL_TYPES: dict[ChannelType, str] = {
    ChannelType.text: "channel",
    ChannelType.news: "channel",
    ChannelType.forum: "channel",
    ChannelType.media: "channel",
    ChannelType.category: "channel",
    ChannelType.voice: "voice",
    ChannelType.stage_voice: "voice",
    ChannelType.public_thread: "thread",
    ChannelType.private_thread: "thread",
    ChannelType.news_thread: "thread",
    ChannelType.private: "dm",
    ChannelType.group: "group_dm",
}


class AssetLike(Protocol):
    """An avatar asset."""

    @property
    def key(self) -> str:
        """The avatar hash."""
        ...

    @property
    def url(self) -> str:
        """The CDN address."""
        ...

    def replace(self, *, size: int, static_format: Literal["png"]) -> AssetLike:
        """Return the asset at another size or format."""
        ...


class Named(Protocol):
    """Anything with an id and a name: guilds, roles, users."""

    @property
    def id(self) -> int:
        """The snowflake."""
        ...

    @property
    def name(self) -> str:
        """The name, or username for users."""
        ...


class UserLike(Named, Protocol):
    """A user or member."""

    @property
    def global_name(self) -> str | None:
        """The display name."""
        ...

    @property
    def bot(self) -> bool:
        """Whether this is a bot account."""
        ...

    @property
    def avatar(self) -> AssetLike | None:
        """The custom avatar, None for a default one."""
        ...


class RoleLike(Named, Protocol):
    """A role."""

    def is_default(self) -> bool:
        """Whether this is the @everyone role."""
        ...


class MemberLike(UserLike, Protocol):
    """A guild member."""

    @property
    def guild(self) -> Named:
        """The guild."""
        ...

    @property
    def nick(self) -> str | None:
        """The guild nickname."""
        ...

    @property
    def roles(self) -> Sequence[RoleLike]:
        """The roles, @everyone included."""
        ...

    @property
    def joined_at(self) -> datetime | None:
        """When they joined the guild."""
        ...

    @property
    def premium_since(self) -> datetime | None:
        """When they started boosting."""
        ...


class ChannelLike(Protocol):
    """Any channel."""

    @property
    def id(self) -> int:
        """The snowflake."""
        ...

    @property
    def type(self) -> ChannelType | None:
        """The channel type."""
        ...


class ActivityLike(Protocol):
    """A presence activity."""

    @property
    def type(self) -> ActivityType:
        """The activity type."""
        ...


def millis(time: datetime | None) -> int | None:
    """Convert a datetime to epoch milliseconds."""
    return None if time is None else int(time.timestamp() * 1000)


def account(user: UserLike) -> Event:
    """Map a user to a seenbook account. Bots get no avatar, like in the Equicord plugin."""
    result: Event = {
        "id": str(user.id),
        "username": clip(user.name),
        "displayName": clip(user.global_name) if user.global_name else None,
        "bot": user.bot,
    }
    if not user.bot:
        avatar = user.avatar
        result["avatar"] = (
            {
                "key": avatar.key,
                "url": avatar.replace(size=AVATAR_SIZE, static_format="png").url,
            }
            if avatar
            else None
        )
    return result


def guild_context(guild: Named) -> Event:
    """Map a guild to a context."""
    return {"type": "guild", "id": str(guild.id), "name": clip(guild.name)}


def channel_context(
    channel: ChannelLike, guild: Named | None = None, fallback: str = "channel"
) -> Event:
    """Map a channel to a context with its guild as parent."""
    kind = CHANNEL_TYPES.get(channel.type, fallback) if channel.type else fallback
    context: Event = {"type": kind, "id": str(channel.id)}
    name = getattr(channel, "name", None)
    if isinstance(name, str) and name:
        context["name"] = clip(name)
    if guild is not None:
        context["parent"] = guild_context(guild)
    return context


def message_seen(
    message_id: int,
    author: UserLike,
    channel: ChannelLike,
    guild: Named | None,
    at: int,
) -> Event:
    """Map a message to a sighting of its author."""
    return {
        "id": f"m:{message_id}",
        "type": "account_seen",
        "at": at,
        "occurrenceId": str(message_id),
        "account": account(author),
        "context": channel_context(channel, guild),
    }


def member_event(member: MemberLike, at: int, prefix: str = "mb") -> Event:
    """Map a member to a membership with nick, roles and dates."""
    roles = [r for r in member.roles if not r.is_default()][:MAX_ROLES]
    return {
        "id": f"{prefix}:{member.guild.id}:{member.id}:{at}",
        "type": "membership",
        "at": at,
        "account": account(member),
        "group": guild_context(member.guild),
        "nick": clip(member.nick) if member.nick else None,
        "roles": [{"id": str(r.id), "name": clip(r.name)} for r in roles],
        "joinedAt": millis(member.joined_at),
        "premiumSince": millis(member.premium_since),
    }


def left_event(guild: Named, user: UserLike, at: int) -> Event:
    """Map a member leaving a guild."""
    return {
        "id": f"ml:{guild.id}:{user.id}:{at}",
        "type": "membership",
        "at": at,
        "account": account(user),
        "group": guild_context(guild),
        "left": True,
    }


def crawl_seen(member: MemberLike, at: int) -> Event:
    """Map a member list row. It updates fields without counting as a sighting."""
    return {
        "id": f"c:{member.guild.id}:{member.id}:{at}",
        "type": "account_seen",
        "at": at,
        "account": account(member),
        "context": guild_context(member.guild),
        "sighting": False,
    }


def voice_events(
    user: UserLike,
    before: ChannelLike | None,
    after: ChannelLike | None,
    guild: Named | None,
    at: int,
) -> list[Event]:
    """Map a voice state change to leave and join presence events."""
    if (before.id if before else None) == (after.id if after else None):
        return []
    acc = account(user)

    def presence(channel: ChannelLike, action: str) -> Event:
        return {
            "id": f"v:{user.id}:{channel.id}:{action}:{at}",
            "type": "presence",
            "at": at,
            "account": acc,
            "context": channel_context(channel, guild, "voice"),
            "action": action,
        }

    events: list[Event] = []
    if before is not None:
        events.append(presence(before, "leave"))
    if after is not None:
        events.append(presence(after, "join"))
    return events


def activity_text(activities: Iterable[ActivityLike]) -> str | None:
    """Join custom status and activity names, like the Equicord plugin."""
    parts: list[str] = []
    for activity in activities:
        attr = "state" if activity.type == ActivityType.custom else "name"
        text = getattr(activity, attr, None)
        if isinstance(text, str) and text:
            parts.append(text)
    return clip(", ".join(parts)) if parts else None


def presence_seen(
    user: UserLike, status: str, activities: Iterable[ActivityLike], at: int
) -> Event:
    """Map a presence update. Offline does not count as a sighting."""
    event: Event = {
        "id": f"p:{user.id}:{status}:{at}",
        "type": "account_seen",
        "at": at,
        "account": {
            **account(user),
            "status": status,
            "activity": activity_text(activities),
        },
    }
    if status == "offline":
        event["sighting"] = False
    return event


def user_seen(user: UserLike, at: int) -> Event:
    """Map a user profile change without counting it as a sighting."""
    return {
        "id": f"u:{user.id}:{at}",
        "type": "account_seen",
        "at": at,
        "account": account(user),
        "sighting": False,
    }


class PresentMember(MemberLike, Protocol):
    """A cached member with presence."""

    @property
    def status(self) -> Status:
        """Online, idle, dnd or offline."""
        ...

    @property
    def activities(self) -> Sequence[ActivityLike]:
        """The current activities."""
        ...


def lookup_events(
    user: UserLike, members: Sequence[PresentMember], at: int, *, presences: bool
) -> list[Event]:
    """Map a lookup the server asked for: the fetched user and their cached memberships.

    Status and activity only come along with the presences intent, because without it every
    cached member reads as offline.
    """
    acc = account(user)
    if presences and members:
        acc["status"] = str(members[0].status)
        acc["activity"] = activity_text(members[0].activities)
    seen: Event = {
        "id": f"l:{user.id}:{at}",
        "type": "account_seen",
        "at": at,
        "account": acc,
        "sighting": False,
    }
    return [seen, *(member_event(m, at, "lk") for m in members)]


def member_changed(before: MemberLike, after: MemberLike) -> bool:
    """Whether a member update changed anything the membership event carries."""
    return (before.nick, [r.id for r in before.roles], before.premium_since) != (
        after.nick,
        [r.id for r in after.roles],
        after.premium_since,
    )
