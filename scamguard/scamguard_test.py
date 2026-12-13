"""Tests for the pure parts of ScamGuard: text, links, hashes, scoring, limits, audit."""

# Expected scores are literal on purpose, inputs use look-alike characters on purpose, and the
# seeded RNG only draws test pictures.
# ruff: noqa: PLR2004, RUF001, S311

import random
from pathlib import Path

from PIL import Image, ImageDraw

from .archive import EvidenceArchive
from .audit import AuditLog, scrub
from .commands import check_tiers
from .gate import Activity, MessageFacts, evaluate
from .limits import ActionLimiter, IncidentDedupe
from .links import (
    DomainBlocklist,
    LinkScorer,
    extract_hosts,
    parse_feed,
    typosquat_target,
)
from .phash import (
    HashStore,
    ahash,
    clean_label,
    decode,
    dhash,
    hamming,
    is_degenerate,
    score_for,
    variants,
)
from .scoring import Signals, Tier, Tiers, combine
from .text import TextScorer, levenshtein, normalize

IMG_SEED = 7


def _scorer(blocked: set[str] | None = None) -> TextScorer:
    bl = DomainBlocklist()
    if blocked:
        bl.replace(blocked, {})
    return TextScorer(LinkScorer(bl))


def _picture(seed: int = IMG_SEED, size: tuple[int, int] = (320, 240)) -> Image.Image:
    rng = random.Random(seed)
    img = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(img)
    for _ in range(25):
        x, y = rng.randrange(size[0]), rng.randrange(size[1])
        colour = tuple(rng.randrange(256) for _ in range(3))
        draw.rectangle(
            (x, y, x + rng.randrange(20, 120), y + rng.randrange(20, 90)), fill=colour
        )
    return img


def _png(img: Image.Image) -> bytes:
    import io  # noqa: PLC0415

    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# text


def test_normalize_folds_confusables_zero_width_and_runs() -> None:
    n = normalize("Frеееe\u200b nіtrо")  # Cyrillic e, i, o and a zero-width space
    assert n.plain == "free nitro"
    assert n.squashed == "freenitro"
    assert n.evasion_density > 0


def test_normalize_fullwidth_and_leet_only_in_words() -> None:
    assert normalize("ＦＲＥＥ").plain == "free"
    n = normalize("n1tr0 for $2,500")
    assert "nitro" in n.leet
    assert "2,500" in n.leet


def test_normalize_empty() -> None:
    assert normalize("   ").plain == ""


def test_levenshtein_bounded() -> None:
    assert levenshtein("discord", "discord", 2) == 0
    assert levenshtein("dlscord", "discord", 2) == 1
    assert levenshtein("abc", "xyzxyz", 2) == 3


def test_single_group_is_capped() -> None:
    assert _scorer().score("giveaway tonight!").score <= 20


def test_scam_copy_scores_high_and_discussion_is_negated() -> None:
    scam = _scorer().score(
        "FREE NITRO giveaway from Discord staff, first 100, click here"
    )
    assert scam.score >= 75
    assert scam.has_destination
    warn = _scorer().score(
        "beware, the free nitro giveaway click here posts are a scam"
    )
    assert warn.negated
    assert warn.score < scam.score


def test_spaced_out_evasion_is_caught() -> None:
    assert any(
        e.layer == "lure" for e in _scorer().score("f r e e  n i t r o").evidence
    )


# links


def test_extract_hosts() -> None:
    hosts = extract_hosts("see https://www.Example.com/x and steamcornmunity.ru, ok.")
    assert hosts == ["example.com", "steamcornmunity.ru"]


def test_link_scoring() -> None:
    links = LinkScorer(DomainBlocklist())
    assert links("https://youtube.com/watch").score == 0
    sq = links("discord-nitro.xyz")
    assert "typosquat of discord" in sq.detail
    assert ".xyz" in sq.detail
    assert typosquat_target("discord.com.evil.io") == "discord"
    assert typosquat_target("example.org") is None


def test_blocklist_matches_parent_and_overrides_cap(tmp_path: Path) -> None:
    bl = DomainBlocklist(tmp_path / "d.txt")
    assert bl.replace({"evil.example"}, {"u": 1})
    assert "login.evil.example" in bl
    assert "example" not in bl
    assert not bl.replace(set(), {})
    assert len(DomainBlocklist(tmp_path / "d.txt")) == 1
    assert _scorer({"evil.example"}).score("evil.example").has_blocked_domain


def test_parse_feed_text_and_json() -> None:
    assert parse_feed("x.txt", "# c\nhttps://www.a.com/p\nb.org\nnot a domain\n") == {
        "a.com",
        "b.org",
    }
    assert parse_feed("x.json", '{"domains": ["c.net", "d"]}') == {"c.net"}
    assert parse_feed("x.json", "{broken") == set()


# hashes


def test_hash_basics() -> None:
    img = _picture()
    assert hamming(0b1011, 0b0001) == 2
    assert is_degenerate(0)
    assert is_degenerate((1 << 64) - 1)
    assert is_degenerate((1 << 15) - 1)
    assert not is_degenerate((1 << 16) - 1)
    assert is_degenerate(dhash(Image.new("RGB", (64, 64), "gray")))
    assert not is_degenerate(dhash(img))
    assert dhash(img) == dhash(img.resize((640, 480)))
    assert hamming(ahash(img), ahash(img.resize((160, 120)))) <= 4


def test_score_bands() -> None:
    assert score_for(0, 0) == 100
    assert score_for(5, 30) == 92
    assert score_for(8, 30) == 0  # the ban band needs aHash agreement
    assert score_for(8, 12) == 78
    assert score_for(6, 12) == 78
    assert score_for(11, 12) == 55
    assert score_for(11, 13) == 0
    assert score_for(12, 0) == 0


def test_variants_cover_rotation_and_mirror() -> None:
    img = _picture()
    d, _ = variants(img)
    for t in (Image.Transpose.ROTATE_90, Image.Transpose.FLIP_LEFT_RIGHT):
        assert min(hamming(dhash(img.transpose(t)), x) for x in d) == 0
    tilted = img.rotate(4, resample=Image.Resampling.BILINEAR, expand=True)
    assert min(hamming(dhash(tilted), x) for x in d) <= 8


def test_hash_store_learn_match_and_unlearn(tmp_path: Path) -> None:
    store = HashStore(tmp_path / "h.json")
    img = _picture()
    entry = store.add(_png(img), "camp", added_by=1, source_message_id=42)
    match = store.match(dhash(img.transpose(Image.Transpose.ROTATE_180)), ahash(img))
    assert match is not None
    assert match.entry.id == entry.id
    assert match.score == 100
    other = _picture(seed=99)
    assert store.match(dhash(other), ahash(other)) is None
    assert len(HashStore(tmp_path / "h.json").entries) == 1
    entry.enabled = False
    assert store.match(dhash(img), ahash(img)) is None
    assert store.remove_where(source_message_id=42) == 1
    assert store.entries == []


def test_hash_store_rejects_plain_images(tmp_path: Path) -> None:
    store = HashStore(tmp_path / "h.json")
    try:
        store.add(_png(Image.new("RGB", (100, 100), "red")), "", 1)
    except ValueError:
        pass
    else:
        raise AssertionError
    assert store.entries == []


# scoring


def test_hash_convicts_alone_and_text_needs_behaviour() -> None:
    tiers = Tiers()
    assert combine(Signals(hash=100), tiers).tier == Tier.CERTAIN
    lonely = combine(Signals(text=90, gate=0), tiers)
    assert lonely.tier == Tier.WATCH
    assert lonely.demoted
    assert combine(Signals(text=90, gate=40), tiers).tier == Tier.CERTAIN


def test_discussion_and_destination_caps() -> None:
    tiers = Tiers()
    assert combine(Signals(text=90, gate=40, negated=True), tiers).tier == Tier.WATCH
    assert (
        combine(Signals(text=90, gate=40, has_destination=False), tiers).tier
        == Tier.WATCH
    )
    blocked = Signals(text=90, gate=0, has_destination=False, has_blocked_domain=True)
    assert combine(blocked, tiers).tier == Tier.WATCH  # normal behaviour still caps it


def test_heat_escalates_one_tier() -> None:
    v = combine(Signals(text=60, gate=40, heat=80), Tiers())
    assert v.escalated
    assert v.tier == Tier.SCAM


def test_behaviour_alone_never_convicts() -> None:
    assert combine(Signals(gate=100), Tiers()).tier == Tier.CLEAN


# behaviour gate


def test_gate_detects_cross_channel_burst() -> None:
    act = Activity()
    base = {"content": "spam", "attachment_names": [], "image_count": 0,
            "mentions_everyone": False, "account_age_s": 1e9, "joined_age_s": 1e8, "role_count": 2}  # fmt: skip
    for ch in (1, 2):
        evaluate(act, MessageFacts(channel_id=ch, **base), 1000.0)  # type: ignore[arg-type]
    res = evaluate(act, MessageFacts(channel_id=3, **base), 1001.0)  # type: ignore[arg-type]
    assert res.score >= 40
    assert any("same content" in s for s in res.signals)


# limits


def test_limiter_trips_and_persists() -> None:
    now = [0.0]
    lim = ActionLimiter(clock=lambda: now[0])
    for _ in range(10):
        assert lim.try_take("ban") is None
    assert lim.try_take("ban")
    assert lim.tripped
    restored = ActionLimiter.from_dict(lim.to_dict())
    assert restored.try_take("delete")
    restored.reset()
    assert restored.try_take("ban") is None


def test_limiter_window_rolls() -> None:
    now = [0.0]
    lim = ActionLimiter(clock=lambda: now[0])
    for _ in range(3):
        assert lim.try_take("kick") is None
    now[0] = 3601
    assert lim.try_take("kick") is None


def test_dedupe_one_incident_per_hour() -> None:
    now = [0.0]
    d = IncidentDedupe(clock=lambda: now[0])
    assert d.admit((1, 2))
    assert not d.admit((1, 2))
    assert d.admit((1, 3))
    d.release((1, 3))
    assert d.admit((1, 3))
    now[0] = 3601
    assert d.admit((1, 2))


def test_dedupe_is_bounded() -> None:
    d = IncidentDedupe(max_keys=10)
    for i in range(100):
        d.admit((0, i))
    assert len(d._seen) <= 11  # noqa: SLF001


# bounded storage


def test_audit_rotates_and_reads(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl", max_bytes=2000, backups=1)
    for i in range(200):
        log.append({"guild": 1, "user": i, "outcomeReason": "deduplicated"})
    files = list(tmp_path.iterdir())
    assert len(files) == 2
    assert sum(f.stat().st_size for f in files) < 2 * 2000 + 200
    recent = log.recent(60, guild_id=1)
    assert recent
    assert recent[-1]["user"] == 199
    try:
        log.append({"outcomeReason": "whatever"})
    except ValueError:
        pass
    else:
        raise AssertionError


def test_archive_byte_cap() -> None:
    arc = EvidenceArchive(max_bytes=1000)
    for user in range(5):
        arc.add(1, user, user, 9, "a.png", b"x" * 400)
    assert arc.bytes_held <= 1000
    assert arc.images(1, 4)


def test_blocklist_refuses_large_shrink(tmp_path: Path) -> None:
    bl = DomainBlocklist(tmp_path / "d.txt")
    assert bl.replace({f"d{i}.example" for i in range(10)}, {})
    assert not bl.replace({"d1.example", "d2.example"}, {})
    assert len(bl) == 10
    assert bl.replace({f"d{i}.example" for i in range(6)}, {})


def test_decode_downscales_and_rejects_garbage() -> None:
    img = decode(_png(_picture(size=(2000, 1000))))
    assert max(img.size) <= 512
    for bad in (b"", b"not an image at all"):
        try:
            decode(bad)
        except ValueError:
            continue
        raise AssertionError


def test_store_falls_back_to_backup_and_debounces_hits(tmp_path: Path) -> None:
    path = tmp_path / "h.json"
    store = HashStore(path)
    first = store.add(_png(_picture()), "one", added_by=5, source_message_id=1)
    store.add(_png(_picture(seed=3)), "two", added_by=6, source_message_id=1)
    store.record_hit(first)
    assert store.dirty
    path.write_text("{corrupt", encoding="utf-8")
    restored = HashStore(path)
    assert [e.label for e in restored.entries] == ["one"]
    assert restored.entries[0].hits == 0
    store.flush()
    assert HashStore(path).entries[0].hits == 1


def test_unteach_only_removes_the_reacting_moderators_entries(tmp_path: Path) -> None:
    store = HashStore(tmp_path / "h.json")
    store.add(_png(_picture()), "a", added_by=5, source_message_id=9)
    store.add(_png(_picture(seed=3)), "b", added_by=6, source_message_id=9)
    assert store.remove_where(source_message_id=9, added_by=5) == 1
    assert [e.label for e in store.entries] == ["b"]
    store.forget_user(6)
    assert store.entries[0].added_by == 0


def test_clean_label_strips_markup() -> None:
    assert clean_label("``` @everyone <@1> camp\n2 ```") == "everyone 1 camp 2"
    assert len(clean_label("x" * 500)) == 60


def test_check_tiers() -> None:
    assert check_tiers({"watch": 35, "suspect": 55, "scam": 75, "certain": 90})
    assert not check_tiers({"watch": 35, "suspect": 80, "scam": 75, "certain": 90})
    assert not check_tiers({"watch": 35, "suspect": 35, "scam": 75, "certain": 90})


def test_audit_scrub(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    for user in (1, 2, 1):
        log.append({"guild": 1, "user": user, "outcomeReason": "shadow"})
    assert scrub(log, 1) == 2
    assert [r["user"] for r in log.recent(60)] == [2]


def test_archive_tracks_retained_members() -> None:
    arc = EvidenceArchive()
    arc.add(1, 2, 3, 4, "a.png", b"x")
    assert not arc.is_retained(1, 2)
    arc.retain(1, 2)
    assert arc.is_retained(1, 2)
