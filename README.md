# blu

Bluscream's Cogs for [Red-DiscordBot](https://github.com/Cog-Creators/Red-DiscordBot/releases).

[![Red-DiscordBot](https://img.shields.io/badge/red--discordbot-v3-red)](https://github.com/Cog-Creators/Red-DiscordBot/releases)
[![Code Style: Black](https://img.shields.io/badge/code%20style-black-000000)](https://github.com/ambv/black)
[![pre-commit.ci status](https://results.pre-commit.ci/badge/github/PhasecoreX/PCXCogs/master.svg)](https://results.pre-commit.ci/latest/github/PhasecoreX/PCXCogs/master)
[![Chat Support](https://img.shields.io/discord/608057344487849989)](https://discord.gg/QzdPp2b)
[![BuyMeACoffee](https://img.shields.io/badge/buy%20me%20a%20coffee-donate-orange)](https://buymeacoff.ee/phasecorex)
[![PayPal](https://img.shields.io/badge/paypal-donate-blue)](https://paypal.me/pcx)

To add these wonderful cogs to your instance, run this command first (`[p]` is your bot prefix):

```
[p]repo add blu https://github.com/Bluscream/red-discordbot-cogs
```

Then install your cog(s) of choice:

```
[p]cog install blu <cog_name>
```

Finally, load your cog(s):

```
[p]load <cog_name>
```

If you don't have an instance, consider using his nice [docker image](https://hub.docker.com/r/phasecorex/red-discordbot)!


## The List of Cogs

### Birthdays

Adds events for user birthdays

### Honeypot

Trap channels that softban or ban spam bots and hacked accounts the moment they post, modelled on RiskyMH's Honeypot bot (DM with recovery steps and rejoin invite, logs, counters, experiments). See [its readme](honeypot/README.md).

### InviteVouch

Vouched single-use invites: members request a 1-person invite through a form (who and why), every invite and join is logged, and an optional per-member allowance can be set (`[p]invitevouch limit`, default unlimited; staff exempt; `reset` frees slots).

### ScamGuard

Image-aware scam detection: moderators teach scam images by reacting to ban reports, and re-posts (rotated, mirrored, tilted or cropped) get a 24-hour temporary ban. Text, link and scam-domain scoring is logged for review. Port of a NadekoBot plugin. See [its readme](scamguard/README.md).

### Sticky

Vendored [ToHubLab sticky](https://github.com/ToHubLab/ToHubLab-Cogs) (MIT, license in `sticky/LICENSE.ToHubLab`) with one patch: the periodic check reposts a sticky that ended up buried (e.g. its debounce timer was lost to a bot restart) once the channel has been quiet for the configured delay.

### VoiceChannelLog

Logs voice joins, leaves, moves, mutes, cameras and streams to the voice channel's own text chat. Port of the Equicord `voiceChannelLog` plugin. See [its readme](voicechannellog/README.md).