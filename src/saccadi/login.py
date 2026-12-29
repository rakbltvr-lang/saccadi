"""Until when this computer's Claude login holds. Signing in is left to Claude Code itself."""

import json
from dataclasses import dataclass
from datetime import datetime

from saccadi.machine import run

CLAUDE = "claude"


@dataclass(frozen=True)
class Status:
    logged_in: bool | None  # None when Claude Code gave no clear answer
    until: datetime | None

    def ended(self, now: datetime) -> bool:
        over = self.until is not None and self.until <= now
        return self.logged_in is False or (self.logged_in is True and over)


async def status() -> Status:
    # The answer also holds the owner's mail address and ids: only these two fields leave here.
    _, output = await run(CLAUDE, "auth", "status")
    try:
        data = json.loads(output)
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("loggedIn"), bool):
        return Status(None, None)
    try:
        until = datetime.fromisoformat(data.get("loginExpiresAt"))  # type: ignore[arg-type]
    except TypeError, ValueError:
        until = None
    return Status(data["loggedIn"], until if until and until.tzinfo else None)
