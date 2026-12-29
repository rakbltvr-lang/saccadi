"""A dead man's switch: Slack itself tells the owner when this computer falls silent during work."""

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime

from saccadi.chat import Chat
from saccadi.i18n import every, t

log = logging.getLogger(__name__)

LEAD_SECONDS = 600.0  # the silence after which Slack posts the alarm
RENEW_SECONDS = 60.0  # often: after a loss of the network the old alarm must still be deletable
RETRY_SECONDS = 60.0  # after a failure
END_SECONDS = 3.0  # the most that the end of the service waits for Slack
WORDS = (
    "the computer has been silent, although work was running"  # tells an alarm from other messages
)


def _clock() -> float:
    """Seconds that go on during sleep and do not follow changes of the wall clock."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


class Silence:
    """What Slack holds is asked from Slack, as a crash or a lost answer hides it from here."""

    def __init__(self, chat: Chat, channel: Callable[[], str]) -> None:
        self._chat = chat
        self._channel = channel
        self._unclear = True  # Slack may hold alarms to remove, such as those of the last run
        self._due = 0  # when the last alarm that was asked for would be posted
        self._asked_at = 0.0
        self._made_at: float | None = None  # of the alarm Slack holds
        self._retry_at = 0.0  # not 0 after a failure

    async def keep(self, working: bool) -> None:
        """Have an alarm pending while there is work and none otherwise; never raises."""
        if _clock() < self._retry_at:
            return
        try:
            await self._keep(working)
            self._retry_at = 0.0
        except Exception:
            if not self._retry_at:  # once, not at every try
                log.exception("silence alarm not up to date")
            self._retry_at = _clock() + RETRY_SECONDS

    async def end(self) -> None:
        """A normal end is no silence. What stays is removed by the next run."""
        try:
            async with asyncio.timeout(END_SECONDS):
                await self._keep(working=False)
        except Exception:
            log.exception("silence alarm not removed")

    async def _keep(self, working: bool) -> None:
        if self._unclear or (not working and self._made_at is not None):
            self._unclear = True
            await self._clean_up(working)  # before a new one, or lost answers would pile them up
            self._unclear = False
        if working and (self._made_at is None or _clock() - self._made_at >= RENEW_SECONDS):
            self._unclear = True
            self._asked_at, now = _clock(), time.time()
            self._due = int(now + LEAD_SECONDS)
            since = datetime.fromtimestamp(now).strftime("%H:%M")
            text = t(
                "🔇 <@{owner}> Since {since} {words} (it may be off, asleep or offline). "
                "The work goes on by itself when it is back.",
                owner=self._chat.owner,
                since=since,
                words=t(WORDS),
            )
            await self._chat.schedule(self._channel(), text, self._due)
            await self._clean_up(working)
            self._unclear = self._made_at is None  # then Slack does not list the new one yet

    async def _clean_up(self, working: bool) -> None:
        """Leave only the last alarm while there is work, else none."""
        channel = self._channel()
        held = await self._chat.scheduled(channel, every(WORDS))
        self._made_at = self._asked_at if working and self._due in held.values() else None
        wanted = ""
        if working and held:  # the last one asked for; without it the latest, so that one is left
            wanted = max(held, key=lambda number: (held[number] == self._due, held[number]))
        for number in held:
            if number != wanted:
                await self._chat.unschedule(channel, number)
