"""Package for the ScamGuard cog."""

import json
from pathlib import Path

from redbot.core.bot import Red

from .tools import ScamGuard

with Path(__file__).parent.joinpath("info.json").open(encoding="utf-8") as fp:
    __red_end_user_data_statement__ = json.load(fp)["end_user_data_statement"]


async def setup(bot: Red) -> None:
    """Load the ScamGuard cog."""
    await bot.add_cog(ScamGuard(bot))
