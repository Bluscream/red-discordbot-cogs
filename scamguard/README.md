# ScamGuard

Image-aware scam detection, ported from a C# NadekoBot plugin. Its narrow, proven job: catch
re-posts of scam images that a moderator has already identified, and temporarily ban the account
that posted them (usually a compromised one).

## How it decides

```text
message -> text/link scoring + behaviour gate (in memory, instant)
        -> bounded queue (200 jobs, at most 50 per server, 3 workers; drops are counted)
        -> download image (8 MB / 16 MP cap, hashed from a 512px copy) -> dHash + aHash
        -> nearest learned variant
        -> optional OCR (observational only)
        -> score combiner -> tier -> enforcement -> audit + log
```

- **Image hashes.** When a moderator teaches an image, ScamGuard stores dHash/aHash for the
  original, its 90/180/270 degree rotations, a mirror, +/-5 degree tilts and a 5% crop. Near-uniform
  images (fewer than 16 or more than 48 of 64 hash bits set) are refused because they would
  match everything. Hash bands: dHash distance <=2 scores 100, <=5 92; <=8 scores 78 and <=11
  scores 55 only when the aHash agrees too (within 12 bits).
- **Text and links.** Unicode folding (fullwidth, styled letters, Cyrillic/Greek look-alikes,
  zero-width tricks, "f r e e  n i t r o"), weighted keyword groups that only add up when several
  co-occur, URL scoring (raw IP, punycode, abuse TLDs, shorteners, typosquats such as
  `discord-nitro.xyz`) and two public scam-domain feeds, refreshed daily. Messages that read as a
  warning ("this is a scam, don't click") or have nowhere to send the victim are capped.
- **Behaviour gate.** Cross-channel bursts, same content in several channels, first image ever,
  image count, @everyone, account and join age, no roles. It never convicts alone, and a known
  image hash does not need it.

## Modes

| Mode | What happens |
| :--- | :--- |
| `hashonly` (default) | Only a learned image match at the ban score (78) acts: recovery DM, then a ban (removes the last hour of messages) that is lifted automatically after 24 hours, but only while the ban still carries ScamGuard's reason. Everything else is logged. |
| `shadow` | Detect and log only. The circuit breaker switches a server here. |
| `full` | Suspect deletes, Scam also times out for 60 minutes, Certain DMs and kicks (timeout/kick once per member per hour). Not recommended: the text and link layers have no measured precision. |

Nothing is enforced in `hashonly` until both the log channel and the report channel exist and
the bot can post (with files) in them. If a ban report still cannot be posted, a notice goes to
the log channel instead.

Safety rails: one incident per member per hour (the rest of a burst is logged as
`deduplicated`), messages older than 5 minutes are not acted on, moderators/admins/the owner and
exempt roles/channels, Red mod/admin roles and automod-immune members are never scanned, and a circuit breaker (10 bans, 3 kicks, 10 timeouts per
hour, 30 deletes per 10 minutes) forces shadow mode until `[p]scamguard untrip`.

## Teaching images

1. When ScamGuard bans someone, or anyone bans an account ScamGuard had flagged, the images it
   saw from them in the last minutes are posted (spoilered) to the report channel with a hammer
   reaction.
2. A moderator reacts with the hammer: those images are learned. Removing the reaction unlearns
   the entries that moderator taught from that report.
3. Or teach directly: `[p]scamguard hash add` with an attached image, or with a link to a message
   in this server that you can read.

Learning is always a human decision; there is no auto-learning.

## Commands (`[p]scamguard`, alias `[p]sg`; slash too)

Moderators (or Ban Members) can use status, `test`, `stats`, `pardon`, `keepbanned`, `hash` and
`feeds`; settings need an admin or Manage Server. Each subcommand carries its own check, so the
slash versions are protected too, and the slash group is hidden from members without Ban Members.

| Command | |
| :--- | :--- |
| *(none)* / `status` | Settings, counters, permissions, circuit breaker |
| `mode <shadow\|hashonly\|full>` | Enforcement mode |
| `enabled <true\|false>` | Turn scanning on or off |
| `threshold <banscore\|banhours\|watch\|suspect\|scam\|certain> <value>` | Ban score (78 to 100), ban hours (24), tier cut-offs (35/55/75/90, must increase) |
| `logchannel [channel]` | Detection log; empty to clear |
| `reportchannel [channel] [emoji]` | Ban reports and the learn reaction |
| `exempt` / `exempt role <role>` / `exempt channel <channel>` | List or toggle exemptions |
| `invite [url]` | Rejoin invite placed in the DM |
| `ocr <true\|false>` | Observational OCR (needs `pytesseract` and the Tesseract binary) |
| `test [image] [text]` | Dry run; nothing is enforced or recorded |
| `stats [hours]` | Detections by tier and outcome from the audit log |
| `pardon <user>` | Lift a ScamGuard temporary ban early (only users with a pending ScamGuard unban) |
| `keepbanned <user>` | Cancel the automatic unban |
| `untrip` | Reset the circuit breaker (mode stays shadow) |
| `hash add [image] [message link] [label]` | Teach images |
| `hash list` / `hash remove <id>` / `hash enable <id>` / `hash disable <id>` | Manage learned images |
| `feeds` / `feeds refresh` | Blocklist status; refresh is bot owner only |

## Files and limits

Stored under the cog's data folder:

- `hashes/<guild id>.json` learned fingerprints (plus `.bak` of the previous write, used if the
  main file is unreadable), capped at 5000 entries per server. Hit counters are saved once a
  minute.
- `audit.jsonl` one line per non-clean detection with an explicit `outcomeReason`
  (`shadow`, `below_threshold`, `not_configured`, `stale`, `deduplicated`, `rate_limited`,
  `missing_permission`, `ban_failed`, `ban_succeeded`, `action_failed`, `action_succeeded`),
  matched hash ids with distances, image counts and queue latency. Rotated at 4 MB with one
  backup, so it never exceeds about 8 MB. It holds scores, ids and truncated matched keywords, not
  message text.
- `domains.txt` cached blocklist (kept when a refresh fails), capped at 500k domains.

In memory: recent images per member (4 messages, 48 MB total, 15 minutes or 3 hours after a
detection) for ban reports, and short activity history for 20k members.

## Install

`Pillow` is installed automatically. OCR is optional: `pip install pytesseract` in the bot's
environment plus the Tesseract binary, then `[p]scamguard ocr true`. Reactions on ban reports need
the reactions intent, which Red enables by default.
