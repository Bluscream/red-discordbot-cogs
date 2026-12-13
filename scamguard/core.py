"""Cog state, message intake, the scan workers and the decision pipeline."""

import asyncio
import contextlib
import logging
import time
from collections import Counter
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

import discord
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path

from . import defaults, enforce, ocr
from .archive import EvidenceArchive
from .audit import AuditLog, scrub, truncate
from .gate import ActivityTracker, GateResult, MessageFacts, evaluate
from .limits import ActionLimiter, IncidentDedupe
from .links import DomainBlocklist, LinkScorer
from .phash import HashStore
from .report import NO_PINGS, detection_embed
from .scan import message_images, scan_images
from .scoring import Mode, Signals, Tier, Tiers, Verdict, combine
from .text import TextScore, TextScorer

log = logging.getLogger("red.blu.scamguard")

QUEUE_CAPACITY = 200
# One noisy server may fill at most a quarter of the queue.
PER_GUILD_QUEUE = QUEUE_CAPACITY // 4
WORKERS = 3
GUILD_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "mode": Mode.HASHONLY.value,
    "ban_score": 78,
    "ban_hours": 24,
    "tiers": {"watch": 35, "suspect": 55, "scam": 75, "certain": 90},
    "log_channel": None,
    "report_channel": None,
    "report_emoji": "\N{HAMMER}",
    "report_without_images": False,
    "exempt_roles": [],
    "exempt_channels": [],
    "ocr": False,
    "invite": "",
    "hash_dm": defaults.DEFAULT_HASH_BAN_DM,
    "appeal_dm": defaults.DEFAULT_APPEAL_DM,
    "timed_bans": {},
    "limiter": {},
}


@dataclass(slots=True)
class Job:
    """One message waiting for a scan worker."""

    message: discord.Message
    member: discord.Member
    settings: dict[str, Any]
    text: TextScore
    gate: GateResult
    images: list[discord.Attachment]
    queued_at: float


class ScamGuardBase(commands.Cog):
    """State, intake and the pipeline; bans, loops and commands live in subclasses."""

    def __init__(self, bot: Red) -> None:
        """Set up config, stores and scorers."""
        self.bot = bot
        self.config = Config.get_conf(
            self, identifier=0x5CA36A12D, force_registration=True
        )
        self.config.register_guild(**GUILD_DEFAULTS)
        self.data = cog_data_path(self)
        self.blocklist = DomainBlocklist(self.data / "domains.txt")
        self.links = LinkScorer(self.blocklist)
        self.scorer = TextScorer(self.links)
        self.audit = AuditLog(self.data / "audit.jsonl")
        self.archive = EvidenceArchive()
        self.activity = ActivityTracker()
        self.dedupe = IncidentDedupe()
        self.notice_dedupe = IncidentDedupe()
        self.stores: dict[int, HashStore] = {}
        self.store_lock = asyncio.Lock()
        self.queue: asyncio.Queue[Job] = asyncio.Queue(QUEUE_CAPACITY)
        self.queued_per_guild: Counter[int] = Counter()
        self.ocr_lock = asyncio.Semaphore(1)
        self.counters = dict.fromkeys(
            ("queued", "dropped_full", "dropped_fair", "processed", "actions"), 0
        )
        self.feeds_refreshed = 0.0
        self._tasks: set[asyncio.Task[None]] = set()
        self._config_lock = asyncio.Lock()
        self.unban_retry: dict[tuple[int, int], tuple[int, float]] = {}

    async def red_delete_data_for_user(self, *, requester: str, user_id: int) -> None:
        """Forget held images always; scrub audit and teacher IDs for strict requests.

        Scheduled unbans are kept for ``user``/``user_strict`` requests, because dropping them
        would turn a temporary ban into a permanent one.
        """
        for guild_id in await self.config.all_guilds():
            self.archive.forget(guild_id, user_id)
        if requester in {"discord_deleted_user", "owner", "user_strict"}:
            await asyncio.get_running_loop().run_in_executor(
                None, scrub, self.audit, user_id
            )
            async with self.store_lock:
                for path in (self.data / "hashes").glob("*.json"):
                    self.store(int(path.stem)).forget_user(user_id)
        if requester in {"discord_deleted_user", "owner"}:
            async with self._config_lock:
                for guild_id in await self.config.all_guilds():
                    async with self.config.guild_from_id(guild_id).timed_bans() as bans:
                        bans.pop(str(user_id), None)

    def spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        """Run a background task that is cancelled on unload."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def store(self, guild_id: int) -> HashStore:
        """Return the guild's hash store, loading it on first use."""
        if guild_id not in self.stores:
            self.stores[guild_id] = HashStore(self.data / "hashes" / f"{guild_id}.json")
        return self.stores[guild_id]

    async def limiter(self, guild: discord.Guild) -> ActionLimiter:
        """Return the persisted limiter state for ``guild``."""
        return ActionLimiter.from_dict(await self.config.guild(guild).limiter())

    @staticmethod
    def _in(channel: discord.abc.Snowflake, ids: list[int]) -> bool:
        parent = getattr(channel, "parent_id", None)
        return channel.id in ids or (parent is not None and parent in ids)

    async def is_exempt(self, message: discord.Message, s: dict[str, Any]) -> bool:
        """Staff channels, exempt channels/roles, the owner, moderators and automod-immune."""
        member = message.author
        if not isinstance(member, discord.Member):
            return True
        p = member.guild_permissions
        return (
            self._in(message.channel, [s["log_channel"], s["report_channel"]])
            or self._in(message.channel, s["exempt_channels"])
            or member.id == member.guild.owner_id
            or any(r.id in s["exempt_roles"] for r in member.roles)
            or p.administrator
            or p.manage_messages
            or p.ban_members
            or p.moderate_members
            or await self.bot.is_mod(member)
            or await self.bot.is_automod_immune(message)
        )

    @staticmethod
    def facts(
        message: discord.Message, member: discord.Member, images: int
    ) -> MessageFacts:
        """Gate inputs for a message."""
        now = discord.utils.utcnow()
        joined = (now - member.joined_at).total_seconds() if member.joined_at else None
        return MessageFacts(
            channel_id=message.channel.id,
            content=message.content,
            attachment_names=[a.filename for a in message.attachments],
            image_count=images,
            mentions_everyone=message.mention_everyone
            or "@everyone" in message.content
            or "@here" in message.content,
            account_age_s=(now - member.created_at).total_seconds(),
            joined_age_s=joined,
            role_count=len(member.roles) - 1,
        )

    @commands.Cog.listener()
    async def on_message_without_command(self, message: discord.Message) -> None:
        """Cheap synchronous scoring, then hand off to the bounded queue."""
        if not message.guild or message.author.bot or message.webhook_id:
            return
        member = message.author
        if not isinstance(member, discord.Member):
            return
        if await self.bot.cog_disabled_in_guild(self, message.guild):
            return
        s = await self.config.guild(message.guild).all()
        if not s["enabled"] or await self.is_exempt(message, s):
            return
        images = message_images(message)
        text = self.scorer.score(message.content)
        gate = evaluate(
            self.activity.get(message.guild.id, member.id),
            self.facts(message, member, len(images)),
            time.time(),
        )
        if not (gate.scan_images or s["mode"] == Mode.HASHONLY):
            images = []
        if not images and text.score < s["tiers"]["watch"] / 2:
            return
        self.enqueue(Job(message, member, s, text, gate, images, time.monotonic()))

    def enqueue(self, job: Job) -> None:
        """Queue a job, dropping it (and counting why) when full or unfair."""
        guild_id = job.member.guild.id
        reason = ""
        if self.queued_per_guild[guild_id] >= PER_GUILD_QUEUE:
            reason = "dropped_fair"
        else:
            try:
                self.queue.put_nowait(job)
            except asyncio.QueueFull:
                reason = "dropped_full"
        if reason:
            self.counters[reason] += 1
            if self.counters[reason] % 25 == 1:
                log.warning(
                    "Scan queue %s: %d job(s) so far", reason, self.counters[reason]
                )
            return
        self.queued_per_guild[guild_id] += 1
        self.counters["queued"] += 1

    async def worker(self) -> None:
        """Process queued jobs forever; one failing job never stops the worker."""
        while True:
            job = await self.queue.get()
            self.queued_per_guild[job.member.guild.id] -= 1
            try:
                await self.process(job)
            except Exception:
                log.exception("Scan job failed")
            finally:
                self.counters["processed"] += 1
                self.queue.task_done()

    async def evaluate_job(
        self, job: Job, *, archive: bool = True
    ) -> tuple[Verdict, dict[str, Any]]:
        """Scan images and combine every signal into a verdict."""
        m = job.message
        guild = job.member.guild
        run_ocr = job.settings["ocr"] and job.gate.run_ocr and ocr.available()
        scan = await scan_images(
            job.images,
            self.store(guild.id),
            self.archive if archive else EvidenceArchive(0),
            (guild.id, job.member.id, m.id, m.channel.id),
            scorer=self.scorer if run_ocr else None,
            ocr_lock=self.ocr_lock,
            record_hits=archive,
        )
        signals = Signals(
            text=job.text.score,
            hash=scan.hash_score,
            gate=job.gate.score,
            heat=self.activity.get(guild.id, job.member.id).heat(time.time()),
            has_destination=job.text.has_destination or scan.has_destination,
            negated=job.text.negated,
            has_blocked_domain=job.text.has_blocked_domain or scan.has_blocked_domain,
        )
        tiers = Tiers(**job.settings["tiers"])
        verdict = combine(signals, tiers, job.text.evidence + scan.evidence)
        stats = {
            "hashMatches": scan.matches,
            "images": {"considered": scan.considered, "fetched": scan.fetched,
                       "rejected": scan.rejected, "ocr": scan.ocr_runs},
        }  # fmt: skip
        return verdict, stats

    async def _enforce(self, job: Job, verdict: Verdict) -> tuple[enforce.Outcome, str]:
        guild = job.member.guild
        conf = self.config.guild(guild)

        async def schedule(expiry: float | None) -> None:
            async with conf.timed_bans() as bans:
                if expiry is None:
                    bans.pop(str(job.member.id), None)
                else:
                    bans[str(job.member.id)] = expiry

        async with self._config_lock:
            settings = await conf.all()
            limiter = ActionLimiter.from_dict(settings["limiter"])
            outcome = await enforce.apply(
                job.message,
                job.member,
                verdict,
                settings,
                limiter,
                self.dedupe,
                schedule,
            )
            await conf.limiter.set(limiter.to_dict())
            if limiter.tripped and settings["mode"] != Mode.SHADOW:
                await conf.mode.set(Mode.SHADOW.value)
                outcome.notes.append("circuit breaker tripped: switched to shadow mode")
        return outcome, settings["mode"]

    async def process(self, job: Job) -> None:
        """Scan, decide, enforce, audit and notify."""
        latency = time.monotonic() - job.queued_at
        guild = job.member.guild
        verdict, stats = await self.evaluate_job(job)
        if verdict.tier == Tier.CLEAN:
            return
        act = self.activity.get(guild.id, job.member.id)
        heat = (
            defaults.HEAT_SUSPECT
            if verdict.tier >= Tier.SUSPECT
            else defaults.HEAT_WATCH
        )
        act.add_heat(heat, time.time())
        self.archive.retain(guild.id, job.member.id)
        # Shielded so unloading the cog cannot cancel between scheduling an unban and banning.
        outcome, mode = await asyncio.shield(self._enforce(job, verdict))
        self.counters["actions"] += outcome.acted
        self.audit.append({
            "guild": guild.id, "channel": job.message.channel.id, "user": job.member.id,
            "message": job.message.id, "tier": verdict.tier.name, "score": round(verdict.score, 1),
            "text": round(verdict.text, 1), "hash": round(verdict.hash, 1),
            "gate": round(verdict.gate, 1), "demoted": verdict.demoted,
            "escalated": verdict.escalated, "mode": mode,
            "action": outcome.description, "acted": outcome.acted,
            "outcomeReason": outcome.reason, "ops": outcome.ops,
            "signals": job.gate.signals, "queueLatencyMs": round(latency * 1000),
            "evidence": [{"layer": e.layer, "detail": truncate(e.detail), "score": round(e.score, 1)}
                         for e in verdict.evidence],
            **stats,
        })  # fmt: skip
        quiet = not outcome.acted and verdict.tier == Tier.WATCH
        if outcome.reason == "ban_succeeded" or (
            quiet and not self.notice_dedupe.admit((guild.id, job.member.id))
        ):
            return
        channel = guild.get_channel(job.settings["log_channel"] or 0)
        if isinstance(channel, discord.TextChannel):
            embed = detection_embed(
                job.message, verdict, mode, outcome.reason, outcome.notes
            )
            with contextlib.suppress(discord.HTTPException):
                await channel.send(embed=embed, allowed_mentions=NO_PINGS)
