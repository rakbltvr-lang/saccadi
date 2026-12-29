"""Everything the bridge says in Slack goes through here, so redaction cannot be forgotten."""

import asyncio
import os
import re
import stat
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, BinaryIO, cast
from urllib.parse import urlsplit

import aiohttp
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from saccadi import cards, config, files
from saccadi.i18n import t

MARKDOWN_LIMIT = 12_000  # Slack's limit for markdown in one message
PREVIEW = 150
TRANSFER_SECONDS = 15 * 60  # a rendered video over a home uplink
THREAD_SECONDS = 7 * 86400.0  # shortcut: missed answers in older threads are not found
SCHEDULE_SECONDS = 10  # for one try
FILE_LIMIT = 1024**3  # Slack's limit for one file
LARGE = 30 * 1024**2  # sending takes long enough to wonder whether anything happens
PIECE = 1024**2


class FileError(Exception):
    """A file that could not be sent or fetched; the message says why."""


def _open(path: Path) -> tuple[BinaryIO, int]:
    """The file and its size; checks what it has open, as another file may have taken the path."""
    # Without waiting, as a pipe has no end.
    file = open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK))  # noqa: SIM115
    try:
        about = os.fstat(file.fileno())
        if files.is_secret(Path(f"/proc/self/fd/{file.fileno()}")):
            raise FileError(t("The Slack tokens are not sent."))
        if not stat.S_ISREG(about.st_mode):
            raise FileError(t("{name} is not a file", name=files.shown(path)))
        if not 0 < about.st_size <= FILE_LIMIT:
            raise FileError(
                t(
                    "{name} has {size} bytes; Slack takes from 1 byte to 1 GB",
                    name=files.shown(path),
                    size=about.st_size,
                )
            )
    except BaseException:
        file.close()
        raise
    return file, about.st_size


async def _pieces(file: BinaryIO, size: int) -> AsyncIterator[bytes]:
    """Exactly the announced size: the file may still change."""
    while size:
        piece = await asyncio.to_thread(file.read, min(PIECE, size))
        if not piece:
            raise FileError(t("the file became shorter while it was sent"))
        size -= len(piece)
        yield piece


class Chat:
    def __init__(self, client: AsyncWebClient, owner: str) -> None:
        self.client = client
        self.owner = owner
        self._transfers = AsyncWebClient(
            token=client.token, base_url=client.base_url, timeout=TRANSFER_SECONDS
        )
        # Without automatic retries: one after a lost answer would schedule a message twice.
        self._scheduler = AsyncWebClient(
            token=client.token,
            base_url=client.base_url,
            timeout=SCHEDULE_SECONDS,
            retry_handlers=[],
        )

    async def post(self, channel: str, text: str, blocks: list[cards.Block] | None = None) -> str:
        response = await self.client.chat_postMessage(
            channel=channel,
            text=cards.redact(text),
            blocks=cards.redact(blocks),
            unfurl_links=False,
            unfurl_media=False,
        )
        return str(response["ts"])

    async def schedule(self, channel: str, text: str, due: int) -> None:
        """Have Slack post a message later, also when this computer is gone by then."""
        await self._scheduler.chat_scheduleMessage(
            channel=channel, text=cards.redact(text), post_at=due
        )

    async def unschedule(self, channel: str, number: str) -> None:
        try:
            await self._scheduler.chat_deleteScheduledMessage(
                channel=channel, scheduled_message_id=number
            )
        except SlackApiError as error:
            # Already deleted or posted, or too late to delete: trying again does not help.
            if error.response["error"] != "invalid_scheduled_message_id":
                raise

    async def scheduled(self, channel: str, words: list[str]) -> dict[str, int]:
        """When each pending message with one of these texts is due, by id."""
        listed = await self._pages(
            self._scheduler.chat_scheduledMessages_list, "scheduled_messages", channel=channel
        )
        # Slack documents the ids here as bare numbers, and with a Q where they are used.
        return {
            f"Q{str(m['id']).removeprefix('Q')}": int(m["post_at"])
            for m in listed
            if any(text in (m.get("text") or "") for text in words)
        }

    async def todos(self, method: str, **fields: Any) -> dict[str, Any]:
        """The owner's To-dos, which Slack opens only to a token of the owner."""
        response = await self.client.api_call(
            f"todos.{method}", json={**cards.redact(fields), "token": config.user_token()}
        )
        return cast(dict[str, Any], response.data)

    async def update(self, channel: str, ts: str, text: str, blocks: list[cards.Block]) -> None:
        await self.client.chat_update(
            channel=channel, ts=ts, text=cards.redact(text), blocks=cards.redact(blocks)
        )

    async def answer(self, channel: str, text: str) -> None:
        """Claude's own words: rendered as markdown, or as a file when Slack would refuse them."""
        text = cards.redact(text)
        if len(text) > MARKDOWN_LIMIT:
            await self.upload(channel, t("answer.md"), text)
            return
        preview = cards.escape(text[:PREVIEW])
        await self.post(channel, preview, [{"type": "markdown", "text": text}])

    async def upload(self, channel: str, name: str, content: str) -> None:
        await self.client.files_upload_v2(
            channel=channel, filename=name, content=cards.redact(content)
        )

    async def send_file(self, channel: str, path: Path, comment: str) -> None:
        """A file from this computer, unchanged."""
        name = files.shown(Path(path.name))
        file, size = await asyncio.to_thread(_open, path)
        with file:
            if size >= LARGE:
                about = cards.escape(
                    t("Sending {name} ({size})…", name=name, size=files.size(size))
                )
                await self.post(channel, f"📤 {about}")
            # Not files_upload_v2, which holds a file in memory three times.
            place = await self._transfers.files_getUploadURLExternal(filename=name, length=size)
            await self._put(place["upload_url"], file, size)
        await self._transfers.files_completeUploadExternal(
            files=[{"id": place["file_id"], "title": name}],
            channel_id=channel,
            initial_comment=cards.redact(comment) or None,
        )

    async def _put(self, url: str, file: BinaryIO, size: int) -> None:
        timeout = aiohttp.ClientTimeout(total=TRANSFER_SECONDS)
        headers = {"Content-Length": str(size)}
        try:
            async with (
                aiohttp.ClientSession(timeout=timeout) as session,
                session.post(
                    url, data=_pieces(file, size), headers=headers, allow_redirects=False
                ) as response,
            ):
                if response.status != 200:
                    raise FileError(t("Slack did not take the file ({why})", why=response.status))
        except aiohttp.ClientError as error:
            if isinstance(error.__cause__, FileError):
                raise error.__cause__ from None
            # Its text may hold the address, which is all it takes to upload in our name.
            raise FileError(
                t("Slack did not take the file ({why})", why=type(error).__name__)
            ) from None

    async def written_since(self, channel: str, since: float) -> list[dict[str, Any]]:
        """Messages of a channel and answers in its threads, oldest first."""
        read = self.client.conversations_history
        recent = await self._pages(
            read, "messages", channel=channel, oldest=f"{since - THREAD_SECONDS:.6f}"
        )
        found = {m["ts"]: m for m in recent if float(m["ts"]) > since}
        for parent in recent:
            if float(parent.get("latest_reply", 0)) > since:
                answers = await self._pages(
                    self.client.conversations_replies,
                    "messages",
                    channel=channel,
                    ts=parent["ts"],
                    oldest=f"{since:.6f}",
                )
                found |= {m["ts"]: m for m in answers if float(m["ts"]) > since}  # has the parent
        return sorted(found.values(), key=lambda message: float(message["ts"]))

    @staticmethod
    async def _pages(
        read: Callable[..., Awaitable[AsyncSlackResponse]], key: str, **about: str
    ) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        cursor = ""
        while True:
            page = await read(
                **about, limit=200, cursor=cursor or None
            )  # an empty one may be refused
            found += cast(list[dict[str, Any]], page[key])
            cursor = (page.get("response_metadata") or {}).get("next_cursor", "")
            if not cursor:
                return found

    async def fetch(self, file: dict[str, Any], folder: Path) -> Path:
        """Save a file the owner attached and return its path."""
        name = re.sub(r"[^\w.-]+", "_", str(file.get("name") or "file")).lstrip(".") or "file"
        url = str(file.get("url_private_download") or file.get("url_private") or "")
        if not url:
            raise FileError(t("{name}: Slack does not show this file to the bot", name=name))
        source, home = urlsplit(url), urlsplit(self.client.base_url).hostname
        # The bot token goes along, so only to Slack: an external file links anywhere.
        local = home == "127.0.0.1"  # the tests
        trusted = home if local else "files.slack.com"
        if source.hostname != trusted or not (local or source.scheme == "https"):
            raise FileError(t("{name} is not a file stored in Slack", name=name))
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = folder / f"{re.sub(r'\W', '', str(file['id']))}-{name}"
        timeout = aiohttp.ClientTimeout(total=TRANSFER_SECONDS)
        headers = {"Authorization": f"Bearer {self.client.token}"}
        async with (
            aiohttp.ClientSession(timeout=timeout, headers=headers) as session,
            session.get(url, allow_redirects=False) as response,
        ):
            # Without the files:read scope Slack answers with a redirect or its sign-in page.
            page = response.content_type == "text/html" and file.get("mimetype") != "text/html"
            if response.status != 200 or page:
                raise FileError(
                    t(
                        "{name} could not be downloaded (the Slack app needs the scope "
                        "files:read; the bot may also be unable to read a file from a "
                        "channel it is not in)",
                        name=name,
                    )
                )
            with target.open("wb") as out:  # noqa: ASYNC230  (small local writes)
                async for chunk in response.content.iter_chunked(1 << 16):
                    out.write(chunk)
        return target

    async def create_channel(self, name: str) -> str:
        """A private channel with the owner in it; a taken name gets a number."""
        channel = ""
        for attempt in range(1, 100):
            suffix = f"-{attempt}" if attempt > 1 else ""
            try:
                created = await self.client.conversations_create(
                    name=name[: 80 - len(suffix)] + suffix, is_private=True
                )
            except SlackApiError as error:
                if error.response["error"] != "name_taken":
                    raise
                continue
            channel = str(cast(dict[str, Any], created["channel"])["id"])
            break
        else:
            raise RuntimeError(f"no free channel name for {name}")
        try:
            await self.client.conversations_invite(channel=channel, users=self.owner)
        except SlackApiError:
            await self.archive(channel)  # the owner could never see it
            raise
        return channel

    async def archive(self, channel: str) -> None:
        await self.client.conversations_archive(channel=channel)
