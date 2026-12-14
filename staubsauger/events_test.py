"""Tests for the Discord to seenbook mapping."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from discord import ActivityType, ChannelType, Status

from . import events

JAN_1_2026_MS = 1767225600000


@dataclass(frozen=True)
class Asset:
    key: str

    def replace(self, *, size: int, static_format: Literal["png"]) -> Asset:
        return RenderedAsset(
            self.key,
            f"https://cdn.discordapp.com/avatars/1/{self.key}.{static_format}?size={size}",
        )

    @property
    def url(self) -> str:
        return ""


@dataclass(frozen=True)
class RenderedAsset(Asset):
    rendered: str = ""

    @property
    def url(self) -> str:
        return self.rendered


@dataclass(frozen=True)
class User:
    id: int = 1
    name: str = "alice"
    global_name: str | None = "Alice"
    bot: bool = False
    avatar: Asset | None = field(default_factory=lambda: Asset("a1b2"))


@dataclass(frozen=True)
class Guild:
    id: int = 900
    name: str = "Cozy Corner"
    member_count: int | None = 10


@dataclass(frozen=True)
class Role:
    id: int
    name: str
    default: bool = False

    def is_default(self) -> bool:
        return self.default


@dataclass(frozen=True)
class Member(User):
    guild: Guild = field(default_factory=Guild)
    nick: str | None = "ally"
    roles: list[Role] = field(
        default_factory=lambda: [Role(900, "@everyone", default=True), Role(5, "Mods")]
    )
    joined_at: datetime | None = datetime(2026, 1, 1, tzinfo=UTC)
    premium_since: datetime | None = None


@dataclass(frozen=True)
class PresentMember(Member):
    status: Status = Status.idle
    activities: list[Activity] = field(default_factory=list)


@dataclass(frozen=True)
class Channel:
    id: int
    type: ChannelType
    name: str | None = "general"


@dataclass(frozen=True)
class Activity:
    type: ActivityType
    name: str | None = None
    state: str | None = None


def test_account_with_avatar_url() -> None:
    assert events.account(User()) == {
        "id": "1",
        "username": "alice",
        "displayName": "Alice",
        "bot": False,
        "avatar": {
            "key": "a1b2",
            "url": "https://cdn.discordapp.com/avatars/1/a1b2.png?size=128",
        },
    }


def test_account_without_avatar_and_bots() -> None:
    assert events.account(User(avatar=None))["avatar"] is None
    assert "avatar" not in events.account(User(bot=True))


def test_message_seen_in_guild_channel() -> None:
    event = events.message_seen(42, User(), Channel(7, ChannelType.text), Guild(), 1000)
    assert event["id"] == "m:42"
    assert event["occurrenceId"] == "42"
    assert event["context"] == {
        "type": "channel",
        "id": "7",
        "name": "general",
        "parent": {"type": "guild", "id": "900", "name": "Cozy Corner"},
    }


def test_dm_context_has_no_parent() -> None:
    event = events.message_seen(
        42, User(), Channel(8, ChannelType.private, None), None, 1000
    )
    assert event["context"] == {"type": "dm", "id": "8"}


def test_member_event_skips_everyone_role() -> None:
    event = events.member_event(Member(), 5)
    assert event["roles"] == [{"id": "5", "name": "Mods"}]
    assert event["joinedAt"] == JAN_1_2026_MS
    assert event["premiumSince"] is None
    assert event["group"]["id"] == "900"
    assert event["nick"] == "ally"


def test_voice_move_is_leave_then_join() -> None:
    old, new = Channel(1, ChannelType.voice, "a"), Channel(2, ChannelType.voice, "b")
    moved = events.voice_events(User(), old, new, Guild(), 9)
    assert [(e["action"], e["context"]["id"], e["context"]["type"]) for e in moved] == [
        ("leave", "1", "voice"),
        ("join", "2", "voice"),
    ]
    assert (
        events.voice_events(User(), old, Channel(1, ChannelType.voice), Guild(), 9)
        == []
    )


def test_presence_activity_and_offline() -> None:
    acts = [
        Activity(ActivityType.custom, "Custom Status", "brb"),
        Activity(ActivityType.playing, "Factorio"),
    ]
    online = events.presence_seen(User(), "online", acts, 1)
    assert online["account"]["activity"] == "brb, Factorio"
    assert "sighting" not in online
    assert events.presence_seen(User(), "offline", [], 1)["sighting"] is False
    # Two statuses in the same millisecond must not collapse into one id.
    assert online["id"] != events.presence_seen(User(), "idle", acts, 1)["id"]


def test_left_and_crawl_rows() -> None:
    assert events.left_event(Guild(), User(), 3)["left"] is True
    assert events.crawl_seen(Member(), 3)["sighting"] is False


def test_member_changed() -> None:
    assert not events.member_changed(Member(), Member())
    assert events.member_changed(Member(), Member(nick="bob"))


def test_lookup_without_presences_leaves_status_out() -> None:
    seen, membership = events.lookup_events(
        User(), [PresentMember()], 1000, presences=False
    )
    assert seen["id"] == "l:1:1000"
    assert seen["sighting"] is False
    assert "status" not in seen["account"]
    assert membership["id"] == "lk:900:1:1000"
    assert membership["nick"] == "ally"


def test_lookup_with_presences_takes_the_first_member() -> None:
    member = PresentMember(activities=[Activity(ActivityType.playing, name="Chess")])
    [seen, *_] = events.lookup_events(
        User(), [member, PresentMember(status=Status.online)], 1, presences=True
    )
    assert seen["account"]["status"] == "idle"
    assert seen["account"]["activity"] == "Chess"


def test_lookup_without_shared_guild_is_the_user_only() -> None:
    assert len(events.lookup_events(User(), [], 1, presences=True)) == 1
