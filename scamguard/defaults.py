"""Built-in detection policy: keyword groups, link lists, gate weights and thresholds.

These are global constants rather than per-guild settings; only the enforcement-relevant knobs
(mode, ban score, tier cut-offs, channels, roles) are configurable per guild.
"""

from types import MappingProxyType

KEYWORD_GROUPS: tuple[tuple[str, float, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "lure",
        25,
        (
            "giveaway", "giving away", "give away", "free nitro", "freenitro", "steam gift",
            "airdrop", "claim your reward", "claim reward", "youve been selected",
            "you have been selected", "you won", "you win", "winner", "prize", "redeem",
            "promo code", "promocode", "free skins", "free robux", "gift card", "giftcard",
            "case opening", "free credits", "everyone who registers", "withdraw the bonus",
            "special promo code", "receive your bonus", "exclusive reward", "bonus immediately",
        ),
        (),
    ),
    (
        "brand",
        20,
        (
            "mrbeast", "mr beast", "elon musk", "elonmusk", "kai cenat", "kaicenat",
            "andrew tate", "andrewtate", "sophie rain", "discord nitro", "discordnitro",
            "nitro", "steam", "steamcommunity", "epicgames", "epic games", "csgo", "cs2",
            "roblox", "binance", "coinbase", "opensea", "metamask", "tesla",
        ),
        (),
    ),
    (
        "impersonation",
        18,
        (
            "official giveaway", "official partner", "discord staff", "steam staff",
            "server owner", "official moderator", "customer service", "account verification",
        ),
        (),
    ),
    (
        "urgency",
        15,
        (
            "first 100", "first100", "limited time offer", "only today", "last chance",
            "expires soon", "ends soon", "act fast", "hurry up", "dont miss", "while stocks last",
            "will be deleted", "only the fastest", "dont miss your chance", "offer is limited",
        ),
        (),
    ),
    (
        "action",
        15,
        (
            "click here", "clickhere", "join now", "claim now", "verify here", "verify now",
            "connect wallet", "login with", "link your", "register now", "download now",
            "check this", "link in bio",
        ),
        (),
    ),
    (
        "casino",
        22,
        (
            "rakeback", "vip club", "vipclub", "active bonuses", "activate code", "promo code",
            "promocode", "bets placed", "withdraw method", "crypto casino",
            "cryptocurrency casino", "bank card", "free gift", "deposit bonus", "wagering",
            "casino", "betting", "slots", "roulette", "jackpot",
        ),
        (),
    ),
    (
        "payout",
        20,
        (
            "withdrawal success", "withdraw success", "was successfully",
            "money will be transferred", "specified wallet", "view on block explorer",
            "network fee", "transfer completed", "usdt", "tether", "trx", "trc20",
            "available to receive", "your balance", "withdrawal of",
        ),
        (),
    ),
    (
        "money",
        12,
        (
            "usd", "usdt", "btc", "bitcoin", "eth", "ethereum", "free money", "i got paid",
            "i actually got paid", "withdraw", "withdrawal", "payout", "cash out", "cashout",
        ),
        (r"\$\s?\d{2,3}(?:[.,]\d{3})*\b", r"\b\d{2,3}(?:[.,]\d{3})*\s?\$"),
    ),
)  # fmt: skip

NEGATION_TERMS = (
    "is a scam", "are a scam", "its a scam", "it's a scam", "this is a scam", "scam",
    "scammer", "phishing", "phish", "dont click", "do not click", "never click",
    "dont fall for", "do not fall for", "beware", "be careful", "warning", "report this",
    "fake link", "stolen account", "compromised", "hacked account", "token logger",
)  # fmt: skip

EVASION_DENSITY_THRESHOLD = 0.05
SINGLE_GROUP_CAP = 20.0
# Kept at zero on purpose: OCR text is recorded for review but cannot raise a verdict.
OCR_WEIGHT = 0.0

LINK_WEIGHTS = MappingProxyType(
    {
        "cap": 70.0,
        "any_url": 8.0,
        "blocklisted": 60.0,
        "abuse_tld": 18.0,
        "shortener": 15.0,
        "typosquat": 45.0,
        "punycode": 25.0,
        "raw_ip": 25.0,
    }
)

ALLOWED_DOMAINS = (
    "discord.com", "discordapp.com", "discord.gg", "discord.gift", "discord.media",
    "cdn.discordapp.com", "media.discordapp.net", "youtube.com", "youtu.be", "twitch.tv",
    "imgur.com", "tenor.com", "giphy.com", "github.com", "githubusercontent.com",
    "steamcommunity.com", "steampowered.com", "reddit.com", "twitter.com", "x.com",
    "wikipedia.org",
)  # fmt: skip

ABUSE_TLDS = (
    "top", "xyz", "cc", "gq", "tk", "ml", "cf", "click", "icu", "lol", "bond", "fun",
    "rest", "zip", "mov", "link", "live", "shop", "ru", "su", "cn",
)  # fmt: skip

SHORTENERS = (
    "bit.ly", "tinyurl.com", "cutt.ly", "is.gd", "rb.gy", "t.ly", "s.id", "shorturl.at",
    "rebrand.ly", "t.co", "goo.gl", "ow.ly",
)  # fmt: skip

TYPOSQUAT_TARGETS = (
    "discord", "discordapp", "steamcommunity", "steampowered", "mrbeast", "nitro",
    "roblox", "epicgames", "binance", "coinbase",
)  # fmt: skip

BLOCKLIST_URLS = (
    "https://raw.githubusercontent.com/Discord-AntiScam/scam-links/main/list.txt",
    "https://raw.githubusercontent.com/nikolaischunk/discord-phishing-links/main/domain-list.json",
)
BLOCKLIST_REFRESH_HOURS = 24
BLOCKLIST_MAX_DOMAINS = 500_000

GATE = MappingProxyType(
    {
        "burst_same_content_multi_channel": 40,
        "burst_multi_channel": 25,
        "first_ever_image": 15,
        "two_images": 15,
        "three_plus_images": 20,
        "mentions_everyone": 15,
        "account_under_1d": 20,
        "account_under_7d": 14,
        "account_under_30d": 7,
        "join_under_1h": 14,
        "join_under_24h": 8,
        "no_roles": 8,
        "established_reduction": -15,
        "established_min_days": 365,
        "established_min_messages": 200,
        "burst_window_seconds": 60,
        "same_content_window_seconds": 10,
        "burst_channel_count": 3,
        "threshold_image": 25,
        "threshold_ocr": 40,
        "min_for_enforcement": 20,
    }
)

HEAT_WATCH = 15.0
HEAT_SUSPECT = 30.0
HEAT_ESCALATE_AT = 60.0
HEAT_HALF_LIFE_MINUTES = 10.0

HASH_DISTANCES = MappingProxyType({100: 2, 92: 5, 78: 8, 55: 11})
CONFIDENT_HASH_SCORE = 78.0
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 16_000_000
MAX_HASH_ENTRIES = 5000

DEFAULT_HASH_BAN_DM = (
    "Your account sent a known scam image in {guild}.\n"
    "You are banned for {hours} hours.\n"
    "Please change your password, revoke active sessions and scan your device for malware.\n"
    "You can join again after {hours} hours: {invite}"
)
DEFAULT_APPEAL_DM = (
    "Your account posted content our filters identified as a scam in {guild}, which usually "
    "means it was compromised by a token stealer. You have been removed from the server, not "
    "banned.\n\nPlease change your password, revoke active sessions, and run a malware scan. "
    "Once your account is secure you are welcome to rejoin: {invite}"
)
